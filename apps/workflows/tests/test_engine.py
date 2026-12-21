"""Tests for the workflow engine (ADR 0021, Execution).

These run against the live Postgres that ``root:services`` boots. imbi-api
is a fake behind ``httpx.MockTransport`` that keeps the idempotency
contract of the deploy and email endpoints; TypeSafe is patched.
"""

import asyncio
import collections
import dataclasses
import datetime
import decimal
import json
import typing
import unittest
import uuid
from collections import abc
from unittest import mock

import fastapi
import httpx
import orjson
import psycopg
from psycopg import rows

from apps.api.tests import secret_support, support
from imbi.api import (
    harness,
    model_calls,
    models,
    secret_broker,
    tickets,
    workflows,
)
from imbi.api.auth import permissions
from imbi.api.endpoints import workflow_runs
from imbi.api.workflows import sweeper
from imbi.common import graph, iggy, pauses, sentry
from imbi.common.auth import encryption
from imbi.common.llm import resolve as llm_resolve
from imbi.common.workflows import graph as wf
from imbi.common.workflows import history, registry, script_runner, step_type
from imbi.common.workflows.registry import search_logs
from imbi.workflows import app, engine, executors, settings, store
from libraries.common.tests.test_plugins import test_registry as registry_tests
from libraries.common.tests.test_plugins import (
    test_workflow_steps as step_tests,
)

CLOSED = {'succeeded', 'failed', 'cancelled', 'timed_out'}
#: The commit that the fake imbi-api resolves every version to.
SHA = 'a' * 40


class Crash(BaseException):
    """Ends a tick the way a killed process does: nothing is recorded."""


class FakeApi:
    """imbi-api's deploy and email endpoints, keyed by ``Idempotency-Key``.

    A key in ``by_key`` with ``None`` is a call that started and did not
    finish: a repeat gets ``409 outcome_unknown``.
    """

    def __init__(self, recipient: str) -> None:
        self.recipient = recipient
        self.dispatches = 0
        self.by_key: dict[str, dict[str, typing.Any] | None] = {}
        self.bodies: list[dict[str, typing.Any]] = []
        #: The paths of the email calls that sent.
        self.emails: list[str] = []
        #: The paths of the ticket failure notices.
        self.ticket_notices: list[str] = []
        #: Addresses that the email endpoint reports as failed.
        self.failed: list[str] = []
        #: The bodies of the Slack calls that posted.
        self.slacks: list[str] = []
        #: The Slack error code that the Slack endpoint reports.
        self.slack_error: str | None = None
        #: Answer the Slack endpoint with ``502 slack_unreachable``.
        self.slack_unreachable = False
        #: Refuse this many calls of any kind with ``httpx.ConnectError``,
        #: as imbi-api does while it restarts.
        self.refused = 0
        #: Fail this many calls of any kind with ``httpx.ReadTimeout``:
        #: the request may have reached imbi-api.
        self.read_timeouts = 0
        #: Answer this many token requests with ``503``.
        self.token_errors = 0
        #: Answer this many Slack calls with ``429 slack_ratelimited``.
        self.slack_ratelimited = 0
        #: The raw path of every request.
        self.paths: list[str] = []
        #: The method and raw path of every request.
        self.requests: list[tuple[str, str]] = []
        #: The person in the role of the assign_ticket endpoint.
        self.assignee: str | None = 'person@example.com'
        #: Answers the get-ticket and update-ticket calls when set.
        self.ticket_step: (
            abc.Callable[[httpx.Request], httpx.Response] | None
        ) = None
        #: Takes the create-ticket calls when set.
        self.create_ticket: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None
        #: Takes the agent task calls when set.
        self.agent: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None
        #: The bodies of the release-notes drafts.
        self.drafts: list[dict[str, typing.Any]] = []
        #: The answer of the release-notes draft endpoint.
        self.draft: dict[str, typing.Any] = {
            'bump': 'minor',
            'version': '1.6.0',
            'reasoning': 'New features.',
            'notes_markdown': '- Add things',
            'degraded': False,
            'commits_considered': 2,
        }
        #: ``'building'``: a promote takes the Release workflow path.
        self.promote_phase: str | None = None
        #: Whether imbi-api watches the build of that path.
        self.promote_watched = True
        #: The newest tag of the project, as ``release-drift`` reports it.
        self.latest_tag: str | None = None
        #: The answers of ``promote-status``, in turn; the last repeats.
        self.promote_statuses: list[dict[str, typing.Any]] = []
        #: Takes the run workflow calls when set.
        self.run_workflow: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None
        #: Takes the run swarm calls when set.
        self.run_swarm: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None
        #: Takes the prompt run calls when set.
        self.llm_call: (
            abc.Callable[
                [httpx.Request],
                httpx.Response | abc.Awaitable[httpx.Response],
            ]
            | None
        ) = None
        #: Takes the plugin step run calls when set.
        self.plugin_step: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None
        #: Takes the HTTP request step calls when set.
        self.http_step: (
            abc.Callable[[httpx.Request], abc.Awaitable[httpx.Response]] | None
        ) = None

    def _once(
        self, request: httpx.Request, act: typing.Callable[[], dict]
    ) -> httpx.Response:
        key = request.headers['Idempotency-Key']
        if key not in self.by_key:
            self.by_key[key] = act()
        if self.by_key[key] is None:
            return httpx.Response(
                409, json={'detail': {'error': 'outcome_unknown'}}
            )
        return httpx.Response(200, json=self.by_key[key])

    def _ticket_notice(self, request: httpx.Request) -> httpx.Response:
        def act() -> dict[str, typing.Any]:
            self.ticket_notices.append(request.url.path)
            return {'ticket': 'T-1', 'commented': True}

        return self._once(request, act)

    def _email(self, request: httpx.Request) -> dict[str, typing.Any]:
        self.emails.append(request.url.path)
        return {'recipients': [self.recipient], 'failed': self.failed}

    def _slack(self, request: httpx.Request) -> dict[str, typing.Any]:
        self.slacks.append(request.url.path)
        if self.slack_error:
            return {'channel': 'C0123456789', 'error': self.slack_error}
        return {
            'channel': 'C0123456789',
            'ts': '1700000000.000100',
            'permalink': 'https://example.slack.com/archives/x',
            'error': None,
        }

    def _release(self, request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if path.endswith('/deployments/promote-status'):
            found = self.promote_statuses
            return httpx.Response(
                200, json=found.pop(0) if len(found) > 1 else found[0]
            )
        if path.endswith('/deployments/release-drift'):
            return httpx.Response(200, json={'latest_tag': self.latest_tag})
        if path.endswith('/deployments/draft-release-notes'):
            self.drafts.append(json.loads(request.content))
            return httpx.Response(200, json=self.draft)
        return None

    def _hook(
        self, path: str
    ) -> abc.Callable[[httpx.Request], typing.Any] | None:
        """The test handler that takes ``path``, if set."""
        if '/agent-task' in path:
            return self.agent
        if '/run-workflow' in path:
            return self.run_workflow
        if '/swarm-run' in path:
            return self.run_swarm
        if path.endswith('/prompts/run'):
            return self.llm_call
        if '/workflow-steps/' in path:
            return self.plugin_step
        if path.endswith('/http'):
            return self.http_step
        if path.endswith(
            (
                '/get-ticket',
                '/update-ticket',
                '/memory-read',
                '/memory-edit',
                '/report-check',
            )
        ):
            return self.ticket_step
        if path.endswith('/create-ticket'):
            return self.create_ticket
        if path.endswith('/ticket-failure-notice'):
            return self._ticket_notice
        return None

    def handle(
        self, request: httpx.Request
    ) -> httpx.Response | abc.Awaitable[httpx.Response]:
        """The transport handler: ``refused`` calls fail to connect."""
        if self.refused:
            self.refused -= 1
            raise httpx.ConnectError('connection refused', request=request)
        if self.read_timeouts:
            self.read_timeouts -= 1
            raise httpx.ReadTimeout('no response', request=request)
        return self(request)

    def __call__(
        self, request: httpx.Request
    ) -> httpx.Response | abc.Awaitable[httpx.Response]:
        self.paths.append(request.url.raw_path.decode())
        self.requests.append((request.method, self.paths[-1]))
        path = request.url.path
        hook = self._hook(path)
        if hook is not None:
            return hook(request)
        if path.endswith(('/email', '/failure-notice')):
            return self._once(request, lambda: self._email(request))
        if path.endswith('/slack'):
            if self.slack_ratelimited:
                self.slack_ratelimited -= 1
                self.slacks.append(path)
                return httpx.Response(
                    429, json={'detail': {'error': 'slack_ratelimited'}}
                )
            if self.slack_unreachable:
                self.slacks.append(path)
                return httpx.Response(
                    502, json={'detail': {'error': 'slack_unreachable'}}
                )
            return self._once(request, lambda: self._slack(request))
        if path.endswith('/assign-ticket'):
            return self._once(
                request,
                lambda: {
                    'task_id': 'T-1',
                    'role': 'reviewer',
                    'assignee': self.assignee,
                },
            )
        if path.endswith('/auth/token'):
            if self.token_errors:
                self.token_errors -= 1
                return httpx.Response(503, text='unavailable')
            return httpx.Response(
                200, json={'access_token': 'token', 'expires_in': 900}
            )
        released = self._release(request) or _logs(request)
        if released is not None:
            return released
        if '/commits/' in path:
            return httpx.Response(200, json={'sha': 'a' * 40})
        if request.method == 'POST' and path.endswith('/deployments'):
            key = request.headers['Idempotency-Key']
            if key not in self.by_key:
                self.dispatches += 1
                body = json.loads(request.content)
                self.bodies.append(body)
                self.by_key[key] = {
                    'run': {
                        'run_id': f'r{self.dispatches}',
                        'status': 'in_progress',
                    },
                    'plugin_id': 'p',
                    'plugin_slug': 'github',
                }
                if body['action'] == 'promote' and self.promote_phase:
                    self.by_key[key] |= {
                        'run': {'run_id': '', 'status': 'queued'},
                        'tag': body['tag'],
                        'phase': self.promote_phase,
                        'artifact_run_id': f'a{self.dispatches}',
                        'watched': self.promote_watched,
                    }
            return httpx.Response(202, json=self.by_key[key])
        if '/runs/' in path:
            run_id = path.rsplit('/', 1)[1]
            return httpx.Response(
                200, json={'run_id': run_id, 'status': 'success'}
            )
        return httpx.Response(404, json={'detail': 'not found'})


def _logs(request: httpx.Request) -> httpx.Response | None:
    """imbi-api's project logs search: one entry."""
    if not request.url.path.endswith('/logs/'):
        return None
    return httpx.Response(
        200, json=search_logs.STEP.sample_output | {'next_cursor': 'c2'}
    )


def _node(
    node_id: str,
    step: str,
    params: dict[str, typing.Any] | None = None,
    join: str = 'any',
) -> dict[str, typing.Any]:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id.title(),
        'position': {'x': 0, 'y': 0},
        'params': params or {},
        'join': join,
    }


def _edge(source: str, target: str, port: int = 0) -> dict[str, typing.Any]:
    return {'source': source, 'port': port, 'target': target}


def _decision(
    response: str, usage: dict[str, typing.Any] | None = None
) -> dict[str, typing.Any]:
    return {
        'model': 'jev',
        'answers': {
            'decision': {
                'type': 'choice',
                'choice': response,
                'probabilities': {response: 0.9},
            }
        },
        'usage': usage or {},
    }


class EngineTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org = f'wfe-{suffix}'
        self.team = f'team-{suffix}'
        self.email = f'ops-{suffix}@example.com'
        self.model = f'model-{suffix}'
        self.provider = f'prov-{suffix}'
        await graph.initialize()
        await workflows.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.definitions = workflows.WorkflowStore(self.pool)
        self.runs = workflows.RunStore(self.pool)
        self.addAsyncCleanup(self._cleanup)
        # What the engine and the run store publish, by stream.
        self.published: dict[str, list[dict[str, typing.Any]]] = (
            collections.defaultdict(list)
        )

        async def publish_rows(
            stream: str, topic: str, rows: list[dict[str, typing.Any]]
        ) -> None:
            self.published[stream] += rows

        patcher = mock.patch.object(
            iggy, 'publish_rows', mock.AsyncMock(side_effect=publish_rows)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: 'Ops'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (u:User {{id: {email}, email: {email}, display_name: 'Ops',
                             is_active: true, is_admin: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'admin'}}]->(o)
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (p:AIProvider {{id: {provider}, slug: {provider},
                                   name: 'TypeSafe', driver: 'typesafe',
                                   enabled: true, org_id: {org},
                                   credentials_encrypted: {key}}})
            CREATE (m:AIModel {{id: {model}, slug: {model}, name: 'Jev',
                                model_id: 'jev-latest', org_id: {org},
                                model_type: 'decision', enabled: true}})
            CREATE (m)-[:SERVED_BY]->(p)
            CREATE (p)-[:BELONGS_TO]->(o)
            CREATE (m)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'team': self.team,
                'email': self.email,
                'provider': self.provider,
                'model': self.model,
                'key': encryption.encrypt_config_value('ts-key'),
            },
            ['id'],
        )
        self.api = FakeApi(self.email)
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.api.handle)
        )
        self.config = settings.Workflows(
            sa_client_id='client',
            sa_client_secret='secret',
            api_url='http://api',
            deploy_poll_seconds=1,
        )
        self.engine = self._engine('worker-a')

    def _engine(self, worker_id: str) -> engine.Engine:
        return engine.Engine(
            store.Store(self.pool, worker_id, self.org),
            executors.Executors(
                executors.Api(self.http, self.config),
                self.graph,
                self.config,
                runs=store.Store(self.pool, worker_id, self.org),
            ),
            self.config,
        )

    async def _crash_on(self, run_id: uuid.UUID, node_id: str) -> None:
        """Run until ``node_id`` acts, then die before the result is
        recorded, and let the lease expire."""
        real = self.engine.steps.run

        async def crashing(call: executors.Call) -> executors.Outcome:
            outcome = await real(call)
            if call.node.id == node_id:
                raise Crash
            return outcome

        self.engine.steps.run = crashing  # type: ignore[method-assign]
        with self.assertRaises(Crash):
            await self._drive(run_id)
        run = await self._run(run_id)
        self.assertEqual(run['steps'][node_id]['status'], 'running')
        self.assertIsNotNone(run['steps'][node_id]['call_started_at'])
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.leases'
                " SET expires_at = NOW() - INTERVAL '1 second'"
                ' WHERE run_id = %s',
                (run_id,),
            )

    async def _cleanup(self) -> None:
        await self.http.aclose()
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {
                'ids': [
                    self.org,
                    self.team,
                    self.email,
                    self.model,
                    self.provider,
                ]
            },
            ['ok'],
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.runs WHERE organization_id = %s',
                (self.org,),
            )
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE organization_id = %s',
                (self.org,),
            )
        await self.pool.close()
        await self.graph.close()

    async def _workflow(
        self,
        nodes: list[dict[str, typing.Any]],
        edges: list[dict[str, typing.Any]],
        settings_: dict[str, typing.Any] | None = None,
        activated_by: str | None = None,
    ) -> uuid.UUID:
        slug = self.slug = f'wf-{uuid.uuid4().hex[:8]}'
        await self.definitions.create(
            self.org,
            slug,
            workflows.Definition(
                name='Deploy guard',
                description='',
                owner_team_id=self.team,
                graph={'nodes': nodes, 'edges': edges},
                settings=settings_ or {},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.definitions.activate(
            self.org, slug, 1, activated_by or self.email, []
        )
        row = await self.definitions.get(self.org, slug)
        assert row is not None
        return row['id']

    async def _start(
        self,
        workflow_id: uuid.UUID,
        payload: dict[str, typing.Any] | None = None,
        activated_by: str | None = None,
    ) -> uuid.UUID:
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='start',
                origin_kind='human',
                origin_id=self.email,
                origin={},
                idempotency_key=None,
                payload=payload or {},
                concurrency_key=None,
                activated_by=activated_by or self.email,
            )
        )
        return row['id']

    async def _drive(
        self,
        run_id: uuid.UUID,
        until: typing.Callable[[dict[str, typing.Any]], bool] | None = None,
        runner: engine.Engine | None = None,
    ) -> dict[str, typing.Any]:
        """Tick until ``until`` holds for the run (default: closed)."""
        runner = runner or self.engine
        done = until or (lambda r: r['status'] in CLOSED)
        # Bound by time, not by ticks: fast ticks must not end the loop
        # before a step timeout of a few seconds elapses (#829).
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15
        while loop.time() < deadline:
            run = await self._run(run_id)
            if done(run):
                if run['status'] in CLOSED:
                    await self._check_history(run)
                return run
            if not await runner.tick():
                await asyncio.sleep(0.05)
        self.fail(f'Run {run_id} did not get there: {await self._run(run_id)}')

    async def _refuse_then(
        self, run_id: uuid.UUID, node_id: str, *, refresh: bool = False
    ) -> dict[str, typing.Any]:
        """Drive to the first refused call of ``node_id``, move the start
        of the outage one hour back, then drive the run to its end with
        no backoff. A refusal that counts from that start fails the
        step; a refusal that starts a new outage waits. ``refresh``
        makes the next call get a new token first."""
        await self._drive(
            run_id,
            until=lambda r: (
                r['steps'].get(node_id, {}).get('error') == 'ConnectError'
            ),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET state = state'
                " || jsonb_build_object('unreachable_since',"
                " NOW() - INTERVAL '1 hour'),"
                " started_at = NOW() - INTERVAL '1 second'"
                ' WHERE run_id = %s AND node_id = %s',
                (run_id, node_id),
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET due_at = NOW()'
                ' WHERE id = %s',
                (run_id,),
            )
        # The last response moves back with the start of the outage.
        api = self.engine.steps.api
        api.answered_at = None
        if refresh:
            api._token = None
        with (
            mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
            mock.patch.object(executors, 'LLM_CALL_POLL_SECONDS', 0),
        ):
            return await self._drive(run_id)

    async def _run(self, run_id: uuid.UUID) -> dict[str, typing.Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT workflow_id FROM workflow_runtime.runs WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        run = await self.runs.get(row[0], run_id)
        assert run is not None
        steps = await self.runs.steps(run_id)
        return {**run, 'steps': {s['node_id']: s for s in steps}}

    async def _events(self, run_id: uuid.UUID) -> list[str]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT seq, type FROM workflow_runtime.run_events'
                ' WHERE run_id = %s ORDER BY seq',
                (run_id,),
            )
            rows = await cur.fetchall()
        self.assertEqual([r[0] for r in rows], list(range(1, len(rows) + 1)))
        return [r[1] for r in rows]

    async def _check_history(self, run: dict[str, typing.Any]) -> None:
        """History shows the steps of a closed run as Postgres does.

        Run detail rebuilds the steps from the events once the sweep
        archives the run (ADR 0021, Run history). Check that for the
        events in Postgres, and for the rows that went to ClickHouse.
        """
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(
                'SELECT * FROM workflow_runtime.run_events WHERE run_id = %s',
                (run['id'],),
            )
            events = await cur.fetchall()
        want = [
            workflow_runs.StepRun.model_validate(s)
            for s in await self.runs.steps(run['id'])
        ]

        def rebuilt(found: list[dict[str, typing.Any]]) -> list[typing.Any]:
            return [
                workflow_runs.StepRun.model_validate(s)
                for s in history.steps(found)
            ]

        self.assertEqual(rebuilt(events), want)
        sent = [
            {**r, 'payload': orjson.loads(r['payload'])}
            for r in self.published[history.EVENTS_STREAM]
            if r['run_id'] == str(run['id'])
        ]
        self.assertEqual(
            sorted(r['seq'] for r in sent),
            list(range(1, run['last_seq'] + 1)),
        )
        self.assertEqual(rebuilt(sent), want)
        summaries = [
            r
            for r in self.published[history.RUNS_STREAM]
            if r['run_id'] == str(run['id'])
        ]
        latest = max(summaries, key=lambda r: r['_row_version'])
        self.assertEqual(latest['status'], run['status'])
        self.assertEqual(latest['_row_version'], run['last_seq'])

    def _states(self, run: dict[str, typing.Any]) -> dict[str, str]:
        return {n: s['status'] for n, s in run['steps'].items()}


class ManualRunTestCase(EngineTestCase):
    async def test_wait_decide_deploy_email(self) -> None:
        workflow_id = await self._workflow(
            [
                _node(
                    'start',
                    'manual',
                    {'inputs': [{'name': 'version', 'type': 'string'}]},
                ),
                _node('pause', 'wait', {'duration': '1s'}),
                _node(
                    'decide',
                    'model_decision',
                    {
                        'model_id': self.model,
                        'prompt': 'Ship {{ trigger.version }}?',
                        'branches': ['ship', 'hold'],
                    },
                ),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '{{ trigger.version }}',
                    },
                ),
                _node(
                    'hold',
                    'email',
                    {
                        'to': [{'kind': 'team', 'id': self.team}],
                        'subject': 'Held',
                        'body': 'Held',
                    },
                ),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'team', 'id': self.team}],
                        'subject': 'Shipped {{ trigger.version }}',
                        'body': 'Deployment {{ ship.deployment_id }}',
                    },
                ),
            ],
            [
                _edge('start', 'pause'),
                _edge('pause', 'decide'),
                _edge('decide', 'ship', 0),
                _edge('decide', 'hold', 1),
                _edge('ship', 'tell', 0),
            ],
        )
        run_id = await self._start(workflow_id, {'version': '1.2.3'})
        with mock.patch(
            'imbi.common.llm.typesafe.decide',
            mock.AsyncMock(return_value=_decision('ship')),
        ) as decide:
            run = await self._drive(run_id)

        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'pause': 'succeeded',
                'decide': 'succeeded',
                'ship': 'succeeded',
                'hold': 'skipped',
                'tell': 'succeeded',
            },
        )
        steps = run['steps']
        self.assertEqual(steps['decide']['port'], 0)
        self.assertEqual(steps['decide']['output']['choice'], 'ship')
        self.assertEqual(
            decide.await_args.args[4]['decision']['instructions'],
            'Ship 1.2.3?',
        )
        self.assertEqual(steps['ship']['input']['version'], '1.2.3')
        self.assertEqual(
            steps['ship']['output'],
            {'deployment_id': 'r1', 'status': 'success'},
        )
        self.assertEqual(self.api.dispatches, 1)
        self.assertEqual(self.api.bodies[0]['ref_label'], '1.2.3')
        self.assertEqual(steps['tell']['output'], {'recipients': [self.email]})
        self.assertEqual(steps['tell']['input']['subject'], 'Shipped 1.2.3')
        self.assertEqual(steps['tell']['input']['body'], 'Deployment r1')
        self.assertEqual(
            self.api.emails,
            [
                f'/organizations/{self.org}/workflows/{self.slug}'
                f'/runs/{run_id}/steps/tell/email'
            ],
        )
        events = await self._events(run_id)
        self.assertEqual(events[:2], ['run.created', 'run.started'])
        self.assertEqual(events[-1], 'run.closed')
        self.assertIn('step.skipped', events)

    async def test_failed_deployment_takes_failed_port(self) -> None:
        original = FakeApi.__call__

        def failing(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if '/runs/' in request.url.path:
                return httpx.Response(
                    200, json={'run_id': 'r1', 'status': 'failure'}
                )
            return original(api, request)

        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
                _node('ok', 'wait', {'duration': '1s'}),
                _node('undo', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'ship'),
                _edge('ship', 'ok', 0),
                _edge('ship', 'undo', 1),
            ],
        )
        run_id = await self._start(workflow_id)
        with mock.patch.object(FakeApi, '__call__', failing):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded')
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'ship': 'failed',
                'ok': 'skipped',
                'undo': 'succeeded',
            },
        )
        self.assertEqual(run['steps']['ship']['attempt'], 1)
        self.assertEqual(self.api.dispatches, 1)

    async def test_timeout_retry_resumes_the_deployment(self) -> None:
        # #829: the retry polls the run that attempt 1 started. It does
        # not resolve the version again or post a new deployment. The
        # lease limits a call to 1s, so the first poll times out with
        # time left in the step.
        self.config.lease_seconds = 31
        original = FakeApi.__call__
        polls: list[str] = []

        async def hang() -> httpx.Response:
            await asyncio.sleep(5)
            return httpx.Response(500)

        def hang_once(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if '/runs/' in request.url.path:
                polls.append(request.url.path)
                if len(polls) == 1:
                    return hang()
            return original(api, request)

        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
            ],
            [_edge('start', 'ship')],
        )
        run_id = await self._start(workflow_id)
        with (
            mock.patch.object(FakeApi, '__call__', hang_once),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(run['steps']['ship']['attempt'], 2)
        self.assertEqual(run['steps']['ship']['output']['deployment_id'], 'r1')
        self.assertEqual(
            sum('/commits/' in p for p in self.api.paths), 1, self.api.paths
        )

    async def test_error_retry_resumes_the_deployment(self) -> None:
        # #829: a failed poll of the run is retried by polling that run
        # again, not by posting a new deployment.
        original = FakeApi.__call__
        polls: list[str] = []

        def flaky(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if '/runs/' in request.url.path:
                polls.append(request.url.path)
                if len(polls) == 1:
                    return httpx.Response(503, json={'detail': 'down'})
            return original(api, request)

        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
            ],
            [_edge('start', 'ship')],
        )
        run_id = await self._start(workflow_id)
        with (
            mock.patch.object(FakeApi, '__call__', flaky),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(run['steps']['ship']['attempt'], 2)
        self.assertEqual(len(polls), 2)
        self.assertEqual(
            sum('/commits/' in p for p in self.api.paths), 1, self.api.paths
        )

    async def _deploy_without_failed_edge(self) -> uuid.UUID:
        """A deploy whose ``Failed`` port has no edge."""
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
                _node('ok', 'wait', {'duration': '1s'}),
            ],
            [_edge('start', 'ship'), _edge('ship', 'ok', 0)],
        )
        return await self._start(workflow_id)

    async def test_error_into_unconnected_failed_port_fails_run(
        self,
    ) -> None:
        original = FakeApi.__call__

        def rejecting(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.url.path.endswith('/deployments'):
                return httpx.Response(422, json={'detail': 'bad'})
            return original(api, request)

        run_id = await self._deploy_without_failed_edge()
        with mock.patch.object(FakeApi, '__call__', rejecting):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(run['error'], ship['error'])
        # The run lists read the failure from the run row (#1336).
        self.assertEqual(
            run['failed_step'],
            {
                'node_key': 'ship',
                'title': ship['title'],
                'node_type': ship['node_type'],
                'attempt': ship['attempt'],
                'error': ship['error'],
                'output': None,
            },
        )
        self.assertEqual(run['steps']['ok']['status'], 'cancelled')
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )

    async def test_failure_into_unconnected_failed_port_fails_run(
        self,
    ) -> None:
        original = FakeApi.__call__

        def failing(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.url.path.endswith('/runs/r1'):
                return httpx.Response(
                    200, json={'run_id': 'r1', 'status': 'failure'}
                )
            return original(api, request)

        run_id = await self._deploy_without_failed_edge()
        with mock.patch.object(FakeApi, '__call__', failing):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['ship']['port'], 1)
        self.assertEqual(run['steps']['ok']['status'], 'cancelled')
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )

    async def test_activator_without_permission_pauses(self) -> None:
        outsider = f'gone-{uuid.uuid4().hex[:8]}@example.com'
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
            ],
            [_edge('start', 'ship')],
            activated_by=outsider,
        )
        run_id = await self._start(workflow_id, activated_by=outsider)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'activator_lacks_permission')
        self.assertEqual(run['failed_step'], {})
        self.assertEqual(self.api.dispatches, 0)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status FROM workflows.workflows WHERE id = %s',
                (workflow_id,),
            )
            self.assertEqual(await cur.fetchone(), ('paused',))


class SecurityTestCase(EngineTestCase):
    async def test_payload_cannot_change_the_url(self) -> None:
        workflow_id = await self._workflow(
            [
                _node(
                    'start',
                    'manual',
                    {'inputs': [{'name': 'version', 'type': 'string'}]},
                ),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '{{ trigger.version }}',
                    },
                ),
            ],
            [_edge('start', 'ship')],
            # The failure policy would call imbi-api.
            {'on_failure': 'none'},
        )
        for bad in ('../../admin?x=1', '1.0/../../x', 'a..b', '%2e%2e'):
            with self.subTest(version=bad):
                run_id = await self._start(workflow_id, {'version': bad})
                run = await self._drive(run_id)
                ship = run['steps']['ship']
                self.assertEqual(ship['status'], 'failed')
                self.assertEqual(ship['error'], 'invalid_version')
                self.assertEqual(ship['attempt'], 1)
        self.assertEqual(self.api.paths, [])
        self.assertEqual(self.api.dispatches, 0)

    async def test_webhook_payload_cannot_change_the_url(self) -> None:
        """A webhook run's payload is the sender's body (ADR 0021)."""
        workflow_id = await self._workflow(
            [
                _node('start', 'webhook', {'webhook_id': 'wh-1'}),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': '{{ trigger.payload.repo }}',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
            ],
            [_edge('start', 'ship')],
            # The failure policy would call imbi-api.
            {'on_failure': 'none'},
        )
        # The run as the run endpoint writes it for a gateway delivery.
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='start',
                origin_kind='webhook',
                origin_id='wh-1',
                origin={'kind': 'webhook', 'webhook_id': 'wh-1'},
                idempotency_key='d-1',
                payload={'payload': {'repo': '../../admin?x=1'}},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        run = await self._drive(row['id'])
        ship = run['steps']['ship']
        self.assertEqual(ship['status'], 'failed')
        self.assertEqual(ship['error'], 'invalid_project_id')
        self.assertEqual(ship['attempt'], 1)
        self.assertEqual(self.api.paths, [])
        self.assertEqual(self.api.dispatches, 0)

    def test_id_allows_the_nanoid_alphabet(self) -> None:
        for good in ('_aBcD3fGh1jKlMnOpQrStU', '-aBcD3fGh1jKlMnOpQrStU', 'a'):
            with self.subTest(good=good):
                executors._check('project_id', good, executors._ID)
        for bad in (
            '',
            '../x',
            'a/b',
            'a.b',
            'a?b',
            '%2e',
            'a' * 129,
            'abc\n',
            '_abc\n',
        ):
            with self.subTest(bad=bad), self.assertRaises(executors.StepError):
                executors._check('project_id', bad, executors._ID)

    def test_path_quotes_every_segment(self) -> None:
        self.assertEqual(
            executors._path('organizations', 'a/../b', 'x?y#z'),
            '/organizations/a%2F..%2Fb/x%3Fy%23z',
        )

    async def test_activator_who_left_the_organization(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1s'}),
            ],
            [_edge('start', 'hold')],
        )
        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Organization)
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )
        run_id = await self._start(workflow_id)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'activator_lacks_permission')
        self.assertEqual(run['steps'], {})
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status FROM workflows.workflows WHERE id = %s',
                (workflow_id,),
            )
            self.assertEqual(await cur.fetchone(), ('paused',))

    async def test_old_activator_does_not_pause_a_new_activation(
        self,
    ) -> None:
        # WFL-4: a run of the old activator fails, but does not pause the
        # workflow that another person activated since.
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1s'}),
            ],
            [_edge('start', 'hold')],
        )
        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Organization)
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )
        run_id = await self._start(workflow_id)
        await self.definitions.activate(
            self.org, self.slug, 1, f'bob-{self.email}', []
        )
        run = await self._drive(run_id)
        self.assertEqual(run['error'], 'activator_lacks_permission')
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status FROM workflows.workflows WHERE id = %s',
                (workflow_id,),
            )
            self.assertEqual(await cur.fetchone(), ('active',))

    async def test_inactive_admin_activator(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1s'}),
            ],
            [_edge('start', 'hold')],
        )
        await self.graph.execute(
            """
            MATCH (u:User {{email: {email}}}) SET u.is_active = false
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['error'], 'activator_lacks_permission')


class StoreTestCase(EngineTestCase):
    async def test_release_after_takeover_keeps_the_schedule(self) -> None:
        workflow_id = await self._workflow([_node('start', 'manual')], [])
        run_id = uuid.uuid4()
        # One transaction, so that no other engine sees the run unleased.
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                'INSERT INTO workflow_runtime.runs (id, organization_id,'
                ' workflow_id, version, trigger_node_id, origin_kind,'
                ' origin_id, activated_by, due_at) VALUES (%s, %s, %s, 1,'
                " 'start', 'human', %s, %s, NOW() + INTERVAL '1 hour')",
                (run_id, self.org, workflow_id, self.email, self.email),
            )
            # Worker b took the run over after the lease of a expired.
            await conn.execute(
                'INSERT INTO workflow_runtime.leases'
                ' (run_id, worker_id, expires_at)'
                " VALUES (%s, 'b', NOW() + INTERVAL '1 hour')",
                (run_id,),
            )
            cur = await conn.execute(
                'SELECT due_at FROM workflow_runtime.runs WHERE id = %s',
                (run_id,),
            )
            before = await cur.fetchone()
        await store.Store(self.pool, 'a').release(
            run_id, datetime.datetime.now(datetime.UTC), before[0]
        )
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT r.due_at, l.worker_id FROM workflow_runtime.runs r'
                ' JOIN workflow_runtime.leases l ON l.run_id = r.id'
                ' WHERE r.id = %s',
                (run_id,),
            )
            self.assertEqual(await cur.fetchone(), (before[0], 'b'))

    async def test_claim_does_not_take_a_live_lease(self) -> None:
        # WFL-1: the claim of b takes its snapshot before a commits its
        # claim, and locks the run after. The lease of a must stay.
        workflow_id = await self._workflow([_node('start', 'manual')], [])
        run_id = await self._start(workflow_id)
        gate = int.from_bytes(uuid.uuid4().bytes[:4]) >> 1
        gated = store._CLAIM.replace(  # pyright: ignore[reportPrivateUsage]
            '   AND r.due_at <= NOW()',
            f'   AND r.due_at <= NOW()'
            f' AND pg_advisory_xact_lock({gate}) IS NOT NULL',
        )
        ttl = datetime.timedelta(seconds=60)
        b = store.Store(self.pool, 'worker-b', self.org)
        async with self.pool.connection() as holder:
            await holder.execute('SELECT pg_advisory_lock(%s)', (gate,))
            with mock.patch.object(store, '_CLAIM', gated):
                claim_b = asyncio.create_task(b.claim(ttl))
                await support.until_blocked_by(self.pool, holder)
            claimed = await self.engine.store.claim(ttl)
            assert claimed is not None
            self.assertEqual(claimed['id'], run_id)
            await holder.execute('SELECT pg_advisory_unlock(%s)', (gate,))
            self.assertIsNone(await claim_b)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT worker_id FROM workflow_runtime.leases'
                ' WHERE run_id = %s',
                (run_id,),
            )
            self.assertEqual(await cur.fetchone(), ('worker-a',))

    async def _release_after_wake(
        self, wake: abc.Callable[[uuid.UUID], abc.Awaitable[object]]
    ) -> None:
        """Claim a run, ``wake`` it, and release it with a later due
        time. The run must be due still (WFL-3)."""
        workflow_id = await self._workflow([_node('start', 'manual')], [])
        run_id = await self._start(workflow_id)
        ttl = datetime.timedelta(seconds=60)
        claimed = await self.engine.store.claim(ttl)
        assert claimed is not None
        await wake(run_id)
        await self.engine.store.release(
            run_id,
            datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1),
            claimed['due_at'],
        )
        claimed = await self.engine.store.claim(ttl)
        assert claimed is not None
        self.assertEqual(claimed['id'], run_id)

    async def test_release_keeps_a_cancel_due(self) -> None:
        await self._release_after_wake(self.runs.cancel)

    async def test_release_keeps_a_wake_due(self) -> None:
        async def wake(run_id: uuid.UUID) -> None:
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE workflow_runtime.runs SET due_at = NOW()'
                    ' WHERE id = %s',
                    (run_id,),
                )

        await self._release_after_wake(wake)

    async def test_a_paused_engine_continues_only_started_runs(self) -> None:
        workflow_id = await self._workflow([_node('start', 'manual')], [])
        queued = await self._start(workflow_id)
        running = await self._start(workflow_id)
        # A pause of its own, so that the engines of other tests run on.
        service = f'workflows-{self.org}'
        self.engine.store.pause_service = service
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running'"
                ' WHERE id = %s',
                (running,),
            )
            await pauses.pause(conn, service, self.email, None)
        ttl = datetime.timedelta(seconds=60)
        run = await self.engine.store.claim(ttl)
        assert run is not None
        self.assertEqual(run['id'], running)
        self.assertIsNone(await self.engine.store.claim(ttl))
        self.assertIsNone(await self.engine.store.next_due())
        async with self.pool.connection() as conn:
            await pauses.resume(conn, service)
        run = await self.engine.store.claim(ttl)
        assert run is not None
        self.assertEqual(run['id'], queued)

    async def test_start_waits_for_a_reopened_run_of_the_key(self) -> None:
        nodes = [_node('start', 'manual')]
        workflow_id = await self._workflow(nodes, [])
        queued = await self._start(workflow_id)
        reopened = await self._start(workflow_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET concurrency_key = 'k'"
                ' WHERE id IN (%s, %s)',
                (queued, reopened),
            )
        run = await self.engine.store.claim(datetime.timedelta(seconds=60))
        assert run is not None
        self.assertEqual(run['id'], queued)
        # An operator reopens the other run between the claim and start.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running'"
                ' WHERE id = %s',
                (reopened,),
            )
        await self.engine._start(  # pyright: ignore[reportPrivateUsage]
            run, engine.wf.Graph.model_validate({'nodes': nodes})
        )
        state = await self._run(queued)
        self.assertEqual((state['status'], state['steps']), ('queued', {}))


class CrashTestCase(EngineTestCase):
    async def test_resume_without_second_deployment(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'deploy',
                    {
                        'project_id': 'p1',
                        'environment': 'staging',
                        'version': '1.0.0',
                    },
                ),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'user', 'id': self.email}],
                        'subject': 'Shipped',
                        'body': '{{ ship.deployment_id }}',
                    },
                ),
            ],
            [_edge('start', 'ship'), _edge('ship', 'tell', 0)],
        )
        run_id = await self._start(workflow_id)
        await self._crash_on(run_id, 'ship')
        self.assertEqual(self.api.dispatches, 1)

        run = await self._drive(run_id, runner=self._engine('worker-b'))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(self.api.dispatches, 1)
        self.assertEqual(run['steps']['ship']['attempt'], 1)
        self.assertEqual(run['steps']['ship']['output']['deployment_id'], 'r1')
        self.assertEqual(run['steps']['tell']['input']['body'], 'r1')
        self.assertEqual(len(self.api.emails), 1)

    async def test_interrupted_email_is_not_sent_twice(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'user', 'id': self.email}],
                        'subject': 'Hello',
                        'body': 'Hello',
                    },
                ),
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )
        run_id = await self._start(workflow_id)
        await self._crash_on(run_id, 'tell')
        run = await self._drive(run_id, runner=self._engine('worker-b'))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 1)
        self.assertEqual(len(self.api.emails), 1)

    async def test_failed_recipient_fails_the_step(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'team', 'id': self.team}],
                        'subject': 'Hello',
                        'body': 'Hello',
                    },
                ),
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )
        self.api.failed = ['gone@example.com']
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed')
        tell = run['steps']['tell']
        self.assertEqual(tell['error'], 'email_failed: gone@example.com')
        self.assertEqual(tell['attempt'], 1)
        self.assertEqual(len(self.api.emails), 1)

    async def _slack_workflow(self) -> uuid.UUID:
        return await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'slack',
                    {'channel': 'C0123456789', 'text': '*Hello*'},
                ),
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )

    async def _assign_run(self) -> tuple[uuid.UUID, dict[str, typing.Any]]:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'assign',
                    'assign_ticket',
                    {'ticket': 'T-1', 'role': 'reviewer'},
                ),
            ],
            [_edge('start', 'assign')],
            {'on_failure': 'none'},
        )
        run_id = await self._start(workflow_id)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        return run_id, run['steps']['assign']

    async def test_assign_ticket_takes_assigned_port(self) -> None:
        run_id, step = await self._assign_run()
        self.assertEqual(step['port'], 0)
        self.assertEqual(step['output']['assignee'], 'person@example.com')
        self.assertEqual(
            [r for r in self.api.requests if r[1].endswith('/assign-ticket')],
            [
                (
                    'POST',
                    f'/organizations/{self.org}/workflows/{self.slug}'
                    f'/runs/{run_id}/steps/assign/assign-ticket',
                )
            ],
        )

    async def test_assign_ticket_empty_role_takes_second_port(self) -> None:
        self.api.assignee = None
        _, step = await self._assign_run()
        self.assertEqual(step['port'], 1)

    async def _ticket_run(
        self,
        step: str,
        params: dict[str, typing.Any],
        answer: httpx.Response,
    ) -> dict[str, typing.Any]:
        """Run one ticket step whose route gives ``answer``; return the
        step."""
        self.api.ticket_step = lambda _request: answer
        workflow_id = await self._workflow(
            [_node('start', 'manual'), _node('ticket', step, params)],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        return typing.cast('dict[str, typing.Any]', run['steps']['ticket'])

    async def test_get_ticket_takes_found_port(self) -> None:
        output = {'task_id': 'T-1', 'stage': 'in_review'}
        step = await self._ticket_run(
            'get_ticket', {'ticket': 'T-1'}, httpx.Response(200, json=output)
        )
        self.assertEqual(step['port'], 0)
        self.assertEqual(step['output'], output)
        self.assertTrue(
            self.api.requests[-1][1].endswith('/steps/ticket/get-ticket')
        )

    async def test_get_ticket_not_found_takes_second_port(self) -> None:
        step = await self._ticket_run(
            'get_ticket',
            {'ticket': 'T-9'},
            httpx.Response(
                422, json={'detail': {'error': 'ticket_not_found'}}
            ),
        )
        self.assertEqual(step['port'], 1)
        self.assertEqual(step['output'], {'task_id': 'T-9'})

    async def test_memory_steps(self) -> None:
        edit = {'command': 'delete', 'path': 'org/a.md'}
        for kind, params, error in (
            ('memory_read', {'path': 'org/a.md'}, 'memory_not_found'),
            ('memory_edit', edit, 'memory_refused'),
        ):
            with self.subTest(kind):
                output = {'path': 'org/a.md', 'version': 1}
                step = await self._ticket_run(
                    kind, params, httpx.Response(200, json=output)
                )
                self.assertEqual((step['port'], step['output']), (0, output))
                step = await self._ticket_run(
                    kind,
                    params,
                    httpx.Response(
                        422,
                        json={'detail': {'error': error, 'message': 'No.'}},
                    ),
                )
                self.assertEqual(step['port'], 1)
        self.assertEqual(
            step['output'], {'path': 'org/a.md', 'message': 'No.'}
        )

    async def test_update_ticket_ports(self) -> None:
        for handed_off, port in ((None, 0), (True, 0), (False, 1)):
            output = {'task_id': 'T-1', 'handed_off': handed_off}
            step = await self._ticket_run(
                'update_ticket',
                {'ticket': 'T-1', 'stage': 'done'},
                httpx.Response(200, json=output),
            )
            self.assertEqual(step['port'], port, handed_off)
            self.assertEqual(step['output'], output)

    async def test_update_ticket_stage_refused_takes_fourth_port(
        self,
    ) -> None:
        output = {'task_id': 'T-1', 'handed_off': None, 'stage_refused': True}
        step = await self._ticket_run(
            'update_ticket',
            {'ticket': 'T-1', 'stage': 'done', 'stage_from': ['testing']},
            httpx.Response(200, json=output),
        )
        self.assertEqual(step['port'], 3)
        self.assertEqual(step['output'], output)

    async def test_update_ticket_refused_after_a_change_fails(self) -> None:
        self.api.ticket_step = lambda _request: httpx.Response(
            200, json={'task_id': 'T-1', 'error': 'session_open'}
        )
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('ticket', 'update_ticket', {'ticket': 'T-1'}),
            ],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['steps']['ticket']['error'], 'session_open')

    async def test_update_ticket_not_found_takes_third_port(self) -> None:
        step = await self._ticket_run(
            'update_ticket',
            {'ticket': 'T-9', 'comment': 'Hi'},
            httpx.Response(
                422, json={'detail': {'error': 'ticket_not_found'}}
            ),
        )
        self.assertEqual(step['port'], 2)

    async def test_report_check(self) -> None:
        output = {'task_id': 'T-1', 'event_id': 'e1'}
        params = {'ticket': 'T-1', 'name': 'error-rate', 'verdict': 'fail'}
        step = await self._ticket_run(
            'report_check', params, httpx.Response(200, json=output)
        )
        self.assertEqual((step['port'], step['output']), (0, output))
        self.assertTrue(
            self.api.requests[-1][1].endswith('/steps/ticket/report-check')
        )
        self.api.ticket_step = lambda _request: httpx.Response(
            422, json={'detail': {'error': 'ticket_not_found'}}
        )
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('ticket', 'report_check', params),
            ],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed', run)

    async def test_update_ticket_sends_its_key(self) -> None:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={'task_id': 'T-1'})

        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('ticket', 'update_ticket', {'ticket': 'T-1'}),
            ],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        self.api.ticket_step = answer
        run_id = await self._start(workflow_id)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            seen[0].headers['Idempotency-Key'], f'{run_id}:ticket'
        )

    async def test_slack_posts_once(self) -> None:
        run_id = await self._start(await self._slack_workflow())
        await self._crash_on(run_id, 'tell')
        run = await self._drive(run_id, runner=self._engine('worker-b'))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            run['steps']['tell']['output'],
            {
                'channel': 'C0123456789',
                'ts': '1700000000.000100',
                'permalink': 'https://example.slack.com/archives/x',
            },
        )
        self.assertEqual(
            self.api.slacks,
            [
                f'/organizations/{self.org}/workflows/{self.slug}'
                f'/runs/{run_id}/steps/tell/slack'
            ],
        )

    async def test_slack_error_fails_the_step(self) -> None:
        self.api.slack_error = 'not_in_channel'
        run = await self._drive(
            await self._start(await self._slack_workflow())
        )
        self.assertEqual(run['status'], 'failed')
        tell = run['steps']['tell']
        self.assertEqual(tell['error'], 'slack_failed: not_in_channel')
        self.assertEqual(tell['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 1)

    async def test_slack_unreachable_is_outcome_unknown(self) -> None:
        """Slack may have posted, so an operator can recover the step."""
        self.api.slack_unreachable = True
        run = await self._drive(
            await self._start(await self._slack_workflow())
        )
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'outcome_unknown')
        tell = run['steps']['tell']
        self.assertEqual(tell['error'], 'outcome_unknown')
        self.assertEqual(tell['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 1)

    async def test_slack_rate_limit_is_retried(self) -> None:
        self.api.slack_ratelimited = 1
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._drive(
                await self._start(await self._slack_workflow())
            )
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 2)
        self.assertEqual(len(self.api.slacks), 2)

    async def test_slack_rate_limit_fails_after_retries(self) -> None:
        self.api.slack_ratelimited = 10
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._drive(
                await self._start(await self._slack_workflow())
            )
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['tell']['error'], 'slack_ratelimited')
        self.assertEqual(len(self.api.slacks), 4)

    async def test_unreachable_api_retries_on_the_longer_backoff(
        self,
    ) -> None:
        # A refused connection waits UNREACHABLE_BACKOFF, not
        # RETRY_BACKOFF: with RETRY_BACKOFF at an hour the retry would
        # not come within the drive.
        self.api.refused = 1
        with (
            mock.patch.object(engine, 'RETRY_BACKOFF', 3600),
            mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0),
        ):
            run = await self._drive(
                await self._start(await self._slack_workflow())
            )
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 1)

    async def test_unreachable_api_does_not_use_the_retries(self) -> None:
        # imbi-api refuses more calls than the step has retries, as in a
        # deploy (#1366). The step waits for it and does not fail.
        self.api.refused = 6
        run_id = await self._start(await self._slack_workflow())
        with mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 1)
        # One retry event for the outage, not one for each refused call.
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT COUNT(*) FROM workflow_runtime.run_events'
                " WHERE run_id = %s AND payload ? 'retry_of'",
                (run_id,),
            )
            row = await cur.fetchone()
        self.assertEqual(row, (1,))

    async def test_unreachable_api_step_with_no_retries_waits(
        self,
    ) -> None:
        # update_ticket has no retries. A refused connection did not send
        # the request, so the step waits for imbi-api and sends it once.
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={'task_id': 'T-1'})

        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('ticket', 'update_ticket', {'ticket': 'T-1'}),
            ],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        self.api.ticket_step = answer
        self.api.refused = 3
        with mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0):
            run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['ticket']['attempt'], 1)
        self.assertEqual(len(seen), 1)

    async def test_read_timeout_uses_the_retries(self) -> None:
        # A read timeout may have sent the request, so it is not an
        # outage: it uses a retry after RETRY_BACKOFF. With
        # UNREACHABLE_BACKOFF at an hour, the outage wait would not
        # retry within the drive.
        self.api.read_timeouts = 1
        with (
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
            mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 3600),
        ):
            run = await self._drive(
                await self._start(await self._slack_workflow())
            )
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 2)
        self.assertEqual(len(self.api.slacks), 1)

    async def test_read_timeout_fails_a_step_with_no_retries(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('ticket', 'update_ticket', {'ticket': 'T-1'}),
            ],
            [_edge('start', 'ticket')],
            {'on_failure': 'none'},
        )
        self.api.read_timeouts = 1
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['steps']['ticket']['error'], 'ReadTimeout')

    async def test_unreachable_api_fails_after_the_limit(self) -> None:
        # The outage is longer than the step timeout and the limit.
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'slack',
                    {'channel': 'C0123456789', 'text': '*Hello*'},
                )
                | {'timeout_seconds': 1},
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )
        self.api.refused = 10**6
        with (
            mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 2),
            mock.patch.object(engine, 'UNREACHABLE_LIMIT', 0),
        ):
            run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['steps']['tell']['error'], 'ConnectError')
        self.assertEqual(run['steps']['tell']['attempt'], 1)

    async def test_unreachable_backoff_is_not_in_the_step_timeout(
        self,
    ) -> None:
        # The backoff is longer than the step timeout. The timeout of the
        # retry counts from the end of the backoff, so the retry still
        # sends its request instead of timing out before it.
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'slack',
                    {'channel': 'C0123456789', 'text': '*Hello*'},
                )
                | {'timeout_seconds': 1, 'retries': 1},
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )
        self.api.refused = 1
        with mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 2):
            run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell']['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 1)

    async def test_unreachable_api_backoff_is_longer(self) -> None:
        # The first retry after a refused connection is due at least
        # UNREACHABLE_BACKOFF seconds out, where an answered error is
        # due after RETRY_BACKOFF.
        self.api.refused = 1
        run_id = await self._start(await self._slack_workflow())
        run = await self._drive(
            run_id,
            until=lambda r: (
                r['steps'].get('tell', {}).get('error') == 'ConnectError'
            ),
        )
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT due_at - NOW() FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        self.assertGreater(
            row[0],
            datetime.timedelta(seconds=engine.UNREACHABLE_BACKOFF * 0.8 - 5),
            run,
        )

    async def test_retry_waits_for_its_backoff_when_claimed_early(
        self,
    ) -> None:
        # The worker stopped after the retry was recorded but before it
        # released the run, so the run's due_at is in the past. The next
        # claim must not send the retry before the backoff ends.
        self.api.refused = 1
        run_id = await self._start(await self._slack_workflow())
        await self._drive(
            run_id,
            until=lambda r: (
                r['steps'].get('tell', {}).get('error') == 'ConnectError'
            ),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs'
                " SET due_at = NOW() - INTERVAL '1 second'"
                ' WHERE id = %s',
                (run_id,),
            )
        self.assertTrue(await self.engine.tick())
        self.assertEqual(len(self.api.slacks), 0)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT due_at - NOW() FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        self.assertGreater(
            row[0],
            datetime.timedelta(seconds=engine.UNREACHABLE_BACKOFF * 0.8 - 5),
        )

    async def _slack_user_workflow(self, user: str) -> uuid.UUID:
        return await self._workflow(
            [
                _node(
                    'start',
                    'manual',
                    {'inputs': [{'name': 'user', 'type': 'string'}]},
                ),
                _node('tell', 'slack', {'user': user, 'text': 'Hello'}),
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )

    async def test_slack_no_slack_user_takes_second_port(self) -> None:
        self.api.slack_error = 'no_slack_user'
        run = await self._drive(
            await self._start(
                await self._slack_user_workflow('{{ trigger.user }}'),
                {'user': 'ada@example.com'},
            )
        )
        self.assertEqual(run['status'], 'succeeded', run)
        tell = run['steps']['tell']
        self.assertEqual(tell['port'], 1)
        self.assertEqual(
            tell['output'], {'channel': '', 'ts': None, 'permalink': None}
        )

    async def test_slack_user_with_no_value_fails(self) -> None:
        run = await self._drive(
            await self._start(
                await self._slack_user_workflow('{{ trigger.user }}'),
                {'user': None},
            )
        )
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['tell']['error'], 'invalid_params')
        self.assertEqual(self.api.slacks, [])

    async def test_slack_rendered_channel_is_checked(self) -> None:
        workflow_id = await self._workflow(
            [
                _node(
                    'start',
                    'manual',
                    {'inputs': [{'name': 'channel', 'type': 'string'}]},
                ),
                _node(
                    'tell',
                    'slack',
                    {'channel': '{{ trigger.channel }}', 'text': 'Hello'},
                ),
            ],
            [_edge('start', 'tell')],
            {'on_failure': 'none'},
        )
        run = await self._drive(
            await self._start(workflow_id, {'channel': '#general'})
        )
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['tell']['error'], 'invalid_params')
        self.assertEqual(self.api.slacks, [])

    async def _slack_reply_workflow(
        self, start: dict[str, typing.Any], thread_ts: str
    ) -> uuid.UUID:
        return await self._workflow(
            [
                start,
                _node(
                    'reply',
                    'slack',
                    {
                        'channel': 'C0123456789',
                        'text': 'Done',
                        'thread_ts': thread_ts,
                    },
                ),
            ],
            [_edge('start', 'reply')],
            {'on_failure': 'none'},
        )

    async def test_slack_thread_ts_from_an_earlier_step(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'slack',
                    {'channel': 'C0123456789', 'text': 'Hello'},
                ),
                _node(
                    'reply',
                    'slack',
                    {
                        'channel': 'C0123456789',
                        'text': 'Done',
                        'thread_ts': '{{ tell.ts }}',
                    },
                ),
            ],
            [_edge('start', 'tell'), _edge('tell', 'reply')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            run['steps']['reply']['input']['thread_ts'], '1700000000.000100'
        )
        self.assertEqual(len(self.api.slacks), 2)

    async def test_slack_thread_ts_with_no_value_fails(self) -> None:
        """A reply does not become a new message in the channel."""
        workflow_id = await self._slack_reply_workflow(
            _node('start', 'webhook', {'webhook_id': 'wh-1'}),
            '{{ trigger.payload.thread_ts }}',
        )
        # The run as the run endpoint writes it for a gateway delivery.
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='start',
                origin_kind='webhook',
                origin_id='wh-1',
                origin={'kind': 'webhook', 'webhook_id': 'wh-1'},
                idempotency_key='d-1',
                payload={'payload': {'thread_ts': None}},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        run = await self._drive(row['id'])
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['reply']['error'], 'invalid_params')
        self.assertEqual(self.api.slacks, [])

    async def test_slack_rendered_thread_ts_is_checked(self) -> None:
        workflow_id = await self._slack_reply_workflow(
            _node(
                'start',
                'manual',
                {'inputs': [{'name': 'thread_ts', 'type': 'string'}]},
            ),
            '{{ trigger.thread_ts }}',
        )
        run = await self._drive(
            await self._start(workflow_id, {'thread_ts': 'yesterday'})
        )
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['reply']['error'], 'invalid_params')
        self.assertEqual(self.api.slacks, [])

    async def test_unknown_outcome_fails_without_retry(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'user', 'id': self.email}],
                        'subject': 'Hello',
                        'body': 'Hello',
                    },
                ),
            ],
            [_edge('start', 'tell')],
        )
        run_id = await self._start(workflow_id)
        # imbi-api began this call before a crash and has no result.
        self.api.by_key[f'{run_id}:tell'] = None
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'outcome_unknown')
        self.assertEqual(run['steps']['tell']['attempt'], 1)
        # No step email; the default failure policy tells the owner team.
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )
        self.assertEqual(
            self.api.by_key[f'{run_id}/failure-notice'],
            {'recipients': [self.email], 'failed': []},
        )

    async def test_node_keyed_on_failure_keeps_the_notice(self) -> None:
        """A step key cannot take the failure notice's key."""
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'on_failure',
                    'email',
                    {
                        'to': [{'kind': 'user', 'id': self.email}],
                        'subject': 'Hello',
                        'body': 'Hello',
                    },
                ),
            ],
            [_edge('start', 'on_failure')],
        )
        run_id = await self._start(workflow_id)
        self.api.by_key[f'{run_id}:on_failure'] = None
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'outcome_unknown')
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )


class BranchTestCase(EngineTestCase):
    async def test_branch_not_taken_and_all_join(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'decide',
                    'model_decision',
                    {
                        'model_id': self.model,
                        'prompt': 'Which?',
                        'branches': ['a', 'b'],
                    },
                ),
                _node('wa', 'wait', {'duration': '1s'}),
                _node('wb', 'wait', {'duration': '1s'}),
                _node('after_b', 'wait', {'duration': '1s'}),
                _node('wc', 'wait', {'duration': '1s'}),
                _node('join', 'wait', {'duration': '1s'}, join='all'),
            ],
            [
                _edge('start', 'decide'),
                _edge('decide', 'wa', 0),
                _edge('decide', 'wb', 1),
                _edge('wb', 'after_b'),
                _edge('start', 'wc'),
                _edge('wa', 'join'),
                _edge('after_b', 'join'),
                _edge('wc', 'join'),
            ],
        )
        run_id = await self._start(workflow_id)
        with mock.patch(
            'imbi.common.llm.typesafe.decide',
            mock.AsyncMock(return_value=_decision('a')),
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        states = self._states(run)
        self.assertEqual(states['wb'], 'skipped')
        self.assertEqual(states['after_b'], 'skipped')
        self.assertEqual(states['join'], 'succeeded')
        steps = run['steps']
        self.assertGreaterEqual(
            steps['join']['started_at'],
            max(steps['wa']['finished_at'], steps['wc']['finished_at']),
        )


class ModelDecisionTestCase(EngineTestCase):
    async def _decide(
        self, usage: dict[str, typing.Any] | None = None
    ) -> dict[str, typing.Any]:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'decide',
                    'model_decision',
                    {
                        'model_id': self.model,
                        'prompt': 'Which?',
                        'branches': ['a', 'b'],
                    },
                ),
            ],
            [_edge('start', 'decide')],
        )
        run_id = await self._start(workflow_id)
        with mock.patch(
            'imbi.common.llm.typesafe.decide',
            mock.AsyncMock(return_value=_decision('a', usage)),
        ):
            return await self._drive(run_id)

    async def test_restricted_model_needs_the_owner_team(self) -> None:
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {model}}})
            SET m.access_scope = 'restricted'
            """,
            {'model': self.model},
        )
        run = await self._decide()
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['steps']['decide']['error'], 'model_unavailable')
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {model}}}), (t:Team {{id: {team}}})
            CREATE (m)-[:ALLOWED_FOR]->(t)
            """,
            {'model': self.model, 'team': self.team},
        )
        run = await self._decide()
        self.assertEqual(run['status'], 'succeeded', run)

    async def test_disabled_provider_is_unavailable(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:AIProvider {{id: {provider}}})
            SET p.enabled = false
            """,
            {'provider': self.provider},
        )
        run = await self._decide()
        self.assertEqual(run['steps']['decide']['error'], 'model_unavailable')

    async def test_provider_with_no_key_is_credentials_missing(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:AIProvider {{id: {provider}}})
            SET p.credentials_encrypted = null
            """,
            {'provider': self.provider},
        )
        run = await self._decide()
        self.assertEqual(
            run['steps']['decide']['error'], 'model_credentials_missing'
        )

    async def test_model_at_its_spend_cap_is_unavailable(self) -> None:
        await tickets.initialize()
        await model_calls.initialize()
        # The spend of the month (zero) is at a cap of zero.
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {model}}})
            SET m.monthly_spend_cap = 0
            """,
            {'model': self.model},
        )
        with self.assertLogs('imbi.workflows.engine', 'WARNING') as logs:
            run = await self._decide()
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['steps']['decide']['error'], 'model_unavailable')
        self.assertIn("'error': 'spend_cap'", '\n'.join(logs.output))

    async def test_decision_spend_counts_against_the_cap(self) -> None:
        await tickets.initialize()
        await model_calls.initialize()
        self.addAsyncCleanup(self._delete_decision_spend)
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {model}}})
            SET m.monthly_spend_cap = '0.00002',
                m.input_cost_per_million = '1',
                m.output_cost_per_million = '2'
            """,
            {'model': self.model},
        )
        # 10 * 1 / 1M + 5 * 2 / 1M = 0.00002 USD: the cap.
        usage = {'input_tokens': 10, 'output_tokens': 5}
        run = await self._decide(usage)
        self.assertEqual(run['status'], 'succeeded', run)
        await executors.drain_spend_writes()
        async with self.graph.pool.connection() as conn:
            spend = await llm_resolve.month_spend(conn, [self.model])
        self.assertEqual(spend, {self.model: decimal.Decimal('0.00002')})
        with self.assertLogs('imbi.workflows.engine', 'WARNING'):
            run = await self._decide(usage)
        self.assertEqual(run['steps']['decide']['error'], 'model_unavailable')

    async def _delete_decision_spend(self) -> None:
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM ai_runtime.decision_spend WHERE ai_model_id = %s',
                (self.model,),
            )


def _count(operator: str, b: int) -> dict[str, typing.Any]:
    return {
        'conditions': [
            {'a': '{{ trigger.count }}', 'operator': operator, 'b': b}
        ]
    }


class ConditionTestCase(EngineTestCase):
    async def _check(
        self, conditions: list[dict[str, typing.Any]], match: str = 'all'
    ) -> dict[str, typing.Any]:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'check',
                    'condition',
                    {'conditions': conditions, 'match': match},
                ),
                _node('yes', 'wait', {'duration': '1s'}),
                _node('no', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'check'),
                _edge('check', 'yes', 0),
                _edge('check', 'no', 1),
            ],
        )
        run_id = await self._start(
            workflow_id, {'count': 5, 'tags': ['a', 'b'], 'name': 'abc'}
        )
        return await self._drive(run_id)

    async def test_whole_references_keep_their_type(self) -> None:
        run = await self._check(
            [
                {
                    'a': '{{ trigger.count }}',
                    'operator': 'greater_than',
                    'b': '3',
                },
                {'a': '{{ trigger.tags }}', 'operator': 'contains', 'b': 'b'},
            ]
        )
        self.assertEqual(run['status'], 'succeeded', run)
        check = run['steps']['check']
        self.assertEqual(check['port'], 0)
        self.assertEqual(
            [(r['a'], r['result']) for r in check['output']['conditions']],
            [(5, True), (['a', 'b'], True)],
        )
        self.assertTrue(check['output']['result'])
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'check': 'succeeded',
                'yes': 'succeeded',
                'no': 'skipped',
            },
        )

    async def test_text_templates_render_as_text(self) -> None:
        run = await self._check(
            [
                {
                    'a': '{{ trigger.count + 1 }}',
                    'operator': 'less_than',
                    'b': '{{ trigger.count }}',
                },
                {'a': '{{ trigger.name }}x', 'operator': 'equals', 'b': 'abc'},
            ],
            match='any',
        )
        self.assertEqual(run['status'], 'succeeded', run)
        check = run['steps']['check']
        self.assertEqual(check['port'], 1)
        self.assertEqual(
            [r['a'] for r in check['output']['conditions']], ['6', 'abcx']
        )
        self.assertEqual(self._states(run)['yes'], 'skipped')
        self.assertEqual(self._states(run)['no'], 'succeeded')

    async def test_an_error_fails_the_run(self) -> None:
        run = await self._check(
            [{'a': '{{ trigger.name }}', 'operator': 'greater_than', 'b': 1}]
        )
        self.assertEqual(run['status'], 'failed', run)
        check = run['steps']['check']
        self.assertEqual(
            (check['status'], check['error']), ('failed', 'not_a_number')
        )
        self.assertEqual(check['attempt'], 1)

    async def _route(
        self, cases: list[dict[str, typing.Any]]
    ) -> dict[str, typing.Any]:
        targets = [f'to{port}' for port in range(len(cases) + 1)]
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('check', 'condition', {'mode': 'case', 'cases': cases}),
                *(
                    _node(target, 'wait', {'duration': '1s'})
                    for target in targets
                ),
            ],
            [
                _edge('start', 'check'),
                *(
                    _edge('check', target, port)
                    for port, target in enumerate(targets)
                ),
            ],
        )
        run_id = await self._start(workflow_id, {'count': 5})
        return await self._drive(run_id)

    async def test_the_matched_case_takes_its_port(self) -> None:
        run = await self._route(
            [
                {**_count('less_than', 3), 'label': 'small'},
                {**_count('greater_than', 3), 'label': 'big'},
            ]
        )
        self.assertEqual(run['status'], 'succeeded', run)
        check = run['steps']['check']
        self.assertEqual(check['port'], 1)
        self.assertEqual(check['output']['case'], 'big')
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'check': 'succeeded',
                'to0': 'skipped',
                'to1': 'succeeded',
                'to2': 'skipped',
            },
        )

    async def test_no_match_takes_the_last_port(self) -> None:
        run = await self._route([_count('less_than', 3), _count('equals', 4)])
        self.assertEqual(run['status'], 'succeeded', run)
        check = run['steps']['check']
        self.assertEqual(check['port'], 2)
        self.assertIsNone(check['output']['case'])
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'check': 'succeeded',
                'to0': 'skipped',
                'to1': 'skipped',
                'to2': 'succeeded',
            },
        )


class CancelTestCase(EngineTestCase):
    async def test_cancel_stops_the_run(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1h'}),
                _node(
                    'tell',
                    'email',
                    {
                        'to': [{'kind': 'user', 'id': self.email}],
                        'subject': 'Done',
                        'body': 'Done',
                    },
                ),
            ],
            [_edge('start', 'hold'), _edge('hold', 'tell')],
        )
        run_id = await self._start(workflow_id)
        await self._drive(
            run_id,
            until=lambda r: bool(r['steps'].get('hold', {}).get('state')),
        )
        self.assertTrue(await self.runs.cancel(run_id))
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(
            self._states(run),
            {'start': 'succeeded', 'hold': 'cancelled', 'tell': 'cancelled'},
        )
        # The history that ClickHouse gets shows the cancelled steps.
        sent = [
            {**r, 'payload': orjson.loads(r['payload'])}
            for r in self.published[history.EVENTS_STREAM]
            if r['run_id'] == str(run_id)
        ]
        self.assertEqual(
            {s['node_id']: s['status'] for s in history.steps(sent)},
            {'start': 'succeeded', 'hold': 'cancelled', 'tell': 'cancelled'},
        )
        self.assertEqual(self.api.emails, [])
        self.assertFalse(await self.runs.cancel(run_id))


class DeletedVersionTestCase(EngineTestCase):
    async def test_run_fails_after_one_tick(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1h'}),
            ],
            [_edge('start', 'hold')],
        )
        run_id = await self._start(workflow_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE id = %s', (workflow_id,)
            )
        self.assertTrue(await self.engine.tick())
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status, error FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        self.assertEqual(row, ('failed', 'workflow_version_missing'))


class ForEachTestCase(EngineTestCase):
    """The for_each step runs its body once per item, one at a time."""

    def _positive(self, value: str = '{{ item }}') -> dict[str, typing.Any]:
        return {
            'conditions': [{'a': value, 'operator': 'greater_than', 'b': 0}]
        }

    async def _loop(
        self,
        items: typing.Any,
        params: dict[str, typing.Any] | None = None,
        *,
        failed_edge: bool = True,
    ) -> dict[str, typing.Any]:
        """Run ``check`` per item: positive items go to ``tell`` (Slack),
        others to ``other``. ``after`` runs on Done, ``alert`` on
        Failed."""
        edges = [
            _edge('start', 'each'),
            _edge('each', 'check', 0),
            _edge('check', 'tell', 0),
            _edge('check', 'other', 1),
            _edge('each', 'after', 1),
        ]
        if failed_edge:
            edges.append(_edge('each', 'alert', 2))
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'each',
                    'for_each',
                    {'items': '{{ trigger.items }}', **(params or {})},
                ),
                _node('check', 'condition', self._positive()),
                _node(
                    'tell',
                    'slack',
                    {
                        'channel': 'C0123456789',
                        'text': '{{ index }}: {{ item }} {{ trigger.who }}'
                        ' {{ check.result }}',
                    },
                ),
                _node(
                    'other',
                    'condition',
                    {
                        'conditions': [
                            {'a': '{{ index }}', 'operator': 'is_not_empty'}
                        ]
                    },
                ),
                _node(
                    'after',
                    'condition',
                    {
                        'conditions': [
                            {
                                'a': '{{ each.results }}',
                                'operator': 'is_not_empty',
                            }
                        ]
                    },
                ),
                _node(
                    'alert',
                    'condition',
                    {
                        'conditions': [
                            {
                                'a': '{{ each.results }}',
                                'operator': 'is_not_empty',
                            }
                        ]
                    },
                ),
            ],
            edges,
            {'on_failure': 'none'},
        )
        run_id = await self._start(workflow_id, {'items': items, 'who': 'ops'})
        return await self._drive(run_id)

    async def test_runs_the_body_once_per_item(self) -> None:
        run = await self._loop([2, -1, 5])
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'each': 'succeeded',
                'check.0': 'succeeded',
                'tell.0': 'succeeded',
                'other.0': 'skipped',
                'check.1': 'succeeded',
                'tell.1': 'skipped',
                'other.1': 'succeeded',
                'check.2': 'succeeded',
                'tell.2': 'succeeded',
                'other.2': 'skipped',
                'after': 'succeeded',
                'alert': 'skipped',
            },
        )
        steps = run['steps']
        self.assertEqual(steps['each']['port'], 1)
        # {{ item }} keeps its type; {{ index }} is the item's position.
        self.assertEqual(steps['check.1']['output']['conditions'][0]['a'], -1)
        self.assertEqual(steps['other.1']['output']['conditions'][0]['a'], 1)
        self.assertEqual(steps['tell.2']['input']['text'], '2: 5 ops True')
        self.assertEqual(
            (steps['tell.2']['node_key'], steps['tell.2']['title']),
            ('tell.2', 'Tell [2]'),
        )
        # One Slack post per item, each under the item's own step and key.
        self.assertEqual(
            self.api.slacks,
            [
                f'/organizations/{self.org}/workflows/{self.slug}'
                f'/runs/{run["id"]}/steps/tell.{i}/slack'
                for i in (0, 2)
            ],
        )
        self.assertEqual(
            sorted(self.api.by_key),
            [f'{run["id"]}:tell.0', f'{run["id"]}:tell.2'],
        )
        results = steps['each']['output']['results']
        self.assertEqual(
            [(r['index'], r['item'], r['status']) for r in results],
            [(0, 2, 'succeeded'), (1, -1, 'succeeded'), (2, 5, 'succeeded')],
        )
        self.assertEqual(set(results[0]['outputs']), {'check', 'tell'})
        self.assertEqual(set(results[1]['outputs']), {'check', 'other'})
        self.assertTrue(steps['after']['output']['result'])
        # One item at a time: each item starts after the last one ended.
        self.assertLessEqual(
            steps['tell.0']['finished_at'], steps['check.1']['started_at']
        )
        self.assertLessEqual(
            steps['other.1']['finished_at'], steps['check.2']['started_at']
        )

    async def test_empty_list_takes_done(self) -> None:
        run = await self._loop([])
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['each']['output'], {'results': []})
        self.assertEqual(run['steps']['each']['port'], 1)
        self.assertEqual(run['steps']['after']['status'], 'succeeded')
        self.assertFalse(any('.' in n for n in run['steps']))

    async def test_more_items_than_max_items_fails(self) -> None:
        # A number in text passes validation, so it is a limit too.
        run = await self._loop([1, 2, 3], {'max_items': '2'})
        self.assertEqual(run['status'], 'succeeded', run)
        each = run['steps']['each']
        self.assertEqual(
            (each['status'], each['error'], each['port']),
            ('failed', 'too_many_items', 2),
        )
        self.assertEqual(run['steps']['alert']['status'], 'succeeded')
        self.assertFalse(any('.' in n for n in run['steps']))
        self.assertEqual(self.api.slacks, [])

    async def test_items_that_are_not_a_list_fail_the_run(self) -> None:
        run = await self._loop('a,b', failed_edge=False)
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['error'], 'items_not_list')

    async def test_failed_item_does_not_stop_the_others(self) -> None:
        run = await self._loop([1, 'x', 3])
        self.assertEqual(run['status'], 'succeeded', run)
        states = self._states(run)
        self.assertEqual(
            {k: v for k, v in states.items() if k.endswith('.1')},
            {
                'check.1': 'failed',
                'tell.1': 'cancelled',
                'other.1': 'cancelled',
            },
        )
        self.assertEqual(run['steps']['check.1']['error'], 'not_a_number')
        self.assertEqual(states['tell.2'], 'succeeded')
        each = run['steps']['each']
        self.assertEqual(
            (each['status'], each['error'], each['port']),
            ('failed', 'item_failed', 2),
        )
        self.assertEqual(
            [r['status'] for r in each['output']['results']],
            ['succeeded', 'failed', 'succeeded'],
        )
        self.assertEqual(
            (states['after'], states['alert']), ('skipped', 'succeeded')
        )

    async def test_failed_item_without_failed_edge_fails_the_run(self) -> None:
        run = await self._loop([1, 'x', 3], failed_edge=False)
        self.assertEqual(run['status'], 'failed', run)
        self.assertEqual(run['error'], 'item_failed')
        # The items after the failed one still ran.
        self.assertEqual(run['steps']['tell.2']['status'], 'succeeded')
        self.assertEqual(run['steps']['after']['status'], 'cancelled')

    async def test_cancel_mid_loop(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('each', 'for_each', {'items': '{{ trigger.items }}'}),
                _node('hold', 'wait', {'duration': '1h'}),
                _node('after', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'each'),
                _edge('each', 'hold', 0),
                _edge('each', 'after', 1),
            ],
        )
        run_id = await self._start(workflow_id, {'items': ['a', 'b']})
        await self._drive(
            run_id,
            until=lambda r: bool(r['steps'].get('hold.0', {}).get('state')),
        )
        self.assertTrue(await self.runs.cancel(run_id))
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'each': 'cancelled',
                'hold.0': 'cancelled',
                'hold.1': 'cancelled',
                'after': 'cancelled',
            },
        )

    async def test_item_step_is_retried(self) -> None:
        self.api.slack_ratelimited = 1
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._loop([1, 2])
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['tell.0']['attempt'], 2)
        self.assertEqual(run['steps']['tell.1']['attempt'], 1)
        self.assertEqual(len(self.api.slacks), 3)

    async def test_skipped_for_each_has_no_item_steps(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('gate', 'condition', self._positive('{{ trigger.n }}')),
                _node('each', 'for_each', {'items': '{{ trigger.items }}'}),
                _node('hold', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'gate'),
                _edge('gate', 'each', 0),
                _edge('each', 'hold', 0),
            ],
        )
        run = await self._drive(
            await self._start(workflow_id, {'n': 0, 'items': [1]})
        )
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            self._states(run),
            {'start': 'succeeded', 'gate': 'succeeded', 'each': 'skipped'},
        )


class RetryTestCase(EngineTestCase):
    async def test_error_is_retried(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'decide',
                    'model_decision',
                    {
                        'model_id': self.model,
                        'prompt': 'Which?',
                        'branches': ['a', 'b'],
                    },
                ),
            ],
            [_edge('start', 'decide')],
        )
        run_id = await self._start(workflow_id)
        decide = mock.AsyncMock(
            side_effect=[
                executors.typesafe.DecisionError('TypeSafe returned HTTP 503'),
                _decision('b'),
            ]
        )
        with (
            mock.patch('imbi.common.llm.typesafe.decide', decide),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['decide']['attempt'], 2)
        self.assertEqual(run['steps']['decide']['port'], 1)
        self.assertEqual(decide.await_count, 2)


class RollbackTestCase(EngineTestCase):
    async def test_last_healthy(self) -> None:
        project = f'proj-{uuid.uuid4().hex[:8]}'
        env = f'env-{uuid.uuid4().hex[:8]}'
        self.addAsyncCleanup(self._delete_nodes, project, env)
        await self.graph.execute(
            """
            CREATE (p:Project {{id: {project}, slug: {project}}})
            CREATE (e:Environment {{id: {env}, slug: {env}}})
            WITH p, e
            MATCH (o:Organization {{id: {org}}})
            CREATE (e)-[:BELONGS_TO]->(o)
            WITH p, e
            UNWIND [['1.0.0', 'success', '2026-01-01'],
                    ['1.1.0', 'success', '2026-02-01'],
                    ['1.2.0', 'failure', '2026-03-01']] AS row
            CREATE (r:Release {{id: {project} + row[0], tag: row[0]}})
            CREATE (d:Deployment {{id: {project} + '-' + row[0],
                                   status: row[1], created_at: row[2]}})
            CREATE (d)-[:BELONGS_TO]->(p)
            CREATE (d)-[:TARGETS]->(e)
            CREATE (r)-[:HAS_DEPLOYMENT]->(d)
            RETURN count(d) AS n
            """,
            {'project': project, 'env': env, 'org': self.org},
            ['n'],
        )
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'undo',
                    'rollback',
                    {
                        'project_id': project,
                        'environment': env,
                        'target': 'last_healthy',
                    },
                ),
            ],
            [_edge('start', 'undo')],
        )
        run_id = await self._start(workflow_id)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(
            self.api.bodies,
            [
                {
                    'action': 'redeploy',
                    'environment': env,
                    'committish': 'a' * 40,
                    'ref_label': '1.1.0',
                }
            ],
        )

    async def test_last_healthy_avoids_the_failed_commit(self) -> None:
        # The newest attempt is not the failed commit, which still serves.
        project = f'proj-{uuid.uuid4().hex[:8]}'
        env = f'env-{uuid.uuid4().hex[:8]}'
        self.addAsyncCleanup(self._delete_nodes, project, env)
        await self.graph.execute(
            """
            CREATE (p:Project {{id: {project}, slug: {project}}})
            CREATE (e:Environment {{id: {env}, slug: {env}}})
            WITH p, e
            MATCH (o:Organization {{id: {org}}})
            CREATE (e)-[:BELONGS_TO]->(o)
            WITH p, e
            UNWIND [['1.0.0', 'aaaaaaa', 'success', '2026-01-01'],
                    ['1.1.0', 'bbbbbbb', 'success', '2026-02-01'],
                    ['1.2.0', 'ccccccc', 'failure', '2026-03-01']] AS row
            CREATE (r:Release {{id: {project} + row[0], tag: row[0],
                                committish: row[1]}})
            CREATE (d:Deployment {{id: {project} + '-' + row[0],
                                   status: row[2], created_at: row[3]}})
            CREATE (d)-[:BELONGS_TO]->(p)
            CREATE (d)-[:TARGETS]->(e)
            CREATE (r)-[:HAS_DEPLOYMENT]->(d)
            RETURN count(d) AS n
            """,
            {'project': project, 'env': env, 'org': self.org},
            ['n'],
        )
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'undo',
                    'rollback',
                    {
                        'project_id': project,
                        'environment': env,
                        'target': 'last_healthy',
                        'avoid_commit': 'b' * 40,
                    },
                ),
            ],
            [_edge('start', 'undo')],
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(self.api.bodies[0]['ref_label'], '1.0.0')

    async def _delete_nodes(self, project: str, env: str) -> None:
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids} OR n.id STARTS WITH {project}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {'ids': [project, env], 'project': project},
            ['ok'],
        )


class ReleaseStepTestCase(EngineTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.project = f'proj-{uuid.uuid4().hex[:8]}'
        self.env = f'env-{uuid.uuid4().hex[:8]}'
        self.addAsyncCleanup(self._delete_nodes)
        await self.graph.execute(
            """
            CREATE (p:Project {{id: {project}, slug: {project}}})
            CREATE (e:Environment {{id: {env}, slug: {env}}})
            WITH e
            MATCH (o:Organization {{id: {org}}})
            CREATE (e)-[:BELONGS_TO]->(o)
            RETURN e.id AS id
            """,
            {'project': self.project, 'env': self.env, 'org': self.org},
            ['id'],
        )

    async def _delete_nodes(self) -> None:
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids} OR n.id STARTS WITH {project}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {'ids': [self.project, self.env], 'project': self.project},
            ['ok'],
        )

    async def _deployed(self, *rows: tuple[str, str, str, str]) -> None:
        """Record deployments to the destination: tag, commit, status, at."""
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project}}}), (e:Environment {{id: {env}}})
            UNWIND {rows} AS row
            CREATE (r:Release {{id: {project} + row[0], tag: row[0],
                                committish: row[1]}})
            CREATE (d:Deployment {{id: {project} + '-' + row[0],
                                   status: row[2], created_at: row[3]}})
            CREATE (p)-[:HAS_RELEASE]->(r)
            CREATE (d)-[:BELONGS_TO]->(p)
            CREATE (d)-[:TARGETS]->(e)
            CREATE (r)-[:HAS_DEPLOYMENT]->(d)
            RETURN count(d) AS n
            """,
            {
                'project': self.project,
                'env': self.env,
                'rows': [list(row) for row in rows],
            },
            ['n'],
        )

    async def _released(self, tag: str, committish: str) -> None:
        """Record a release that the destination has not run."""
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project}}})
            CREATE (r:Release {{id: {project} + {tag}, tag: {tag},
                                committish: {committish}}})
            CREATE (p)-[:HAS_RELEASE]->(r)
            RETURN r.id AS id
            """,
            {'project': self.project, 'tag': tag, 'committish': committish},
            ['id'],
        )

    async def _failed_build(self, tag: str, committish: str) -> None:
        await self._released(tag, committish)
        await self.graph.execute(
            """
            MATCH (r:Release {{id: {release}}})
            CREATE (b:Blocker {{id: {release} + '-b', status: 'open',
                                type: 'build-failure'}})
            CREATE (r)-[:BLOCKED_BY]->(b)
            RETURN b.id AS id
            """,
            {'release': self.project + tag},
            ['id'],
        )

    async def _promote(self, **params: typing.Any) -> uuid.UUID:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'ship',
                    'release',
                    {
                        'project_id': self.project,
                        'from_environment': 'testing',
                        'environment': self.env,
                        'commit': '0123abc',
                        **params,
                    },
                ),
                _node('ok', 'wait', {'duration': '1s'}),
                _node('undo', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'ship'),
                _edge('ship', 'ok', 0),
                _edge('ship', 'undo', 1),
            ],
        )
        return await self._start(workflow_id)

    def _promotion(self, tag: str, notes: str) -> dict[str, typing.Any]:
        return {
            'action': 'promote',
            'from_environment': 'testing',
            'to_environment': self.env,
            'from_committish': SHA,
            'tag': tag,
            'release_notes_markdown': notes,
        }

    async def test_promotes_once_and_never_acknowledges_ci(self) -> None:
        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self.api.bodies, [self._promotion('1.4.0', 'Notes.')])
        self.assertIn(f'{run_id}:ship', self.api.by_key)
        self.assertEqual(self.api.drafts, [])
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('succeeded', 0))
        self.assertEqual(
            ship['output'],
            {
                'deployment_id': 'r1',
                'deployment_run_id': 'r1',
                'status': 'success',
                'tag': '1.4.0',
                'release_notes': 'Notes.',
                'degraded': False,
                'error': None,
            },
        )

    async def test_untagged_source_drafts_the_release(self) -> None:
        await self._deployed(
            ('1.3.0', 'c130', 'success', '2026-01-01'),
            ('1.4.0', 'c140', 'success', '2026-02-01'),
            ('1.5.0', 'c150', 'failed', '2026-03-01'),
        )
        run = await self._drive(await self._promote())
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(
            self.api.drafts,
            [{'base_sha': '1.4.0', 'head_sha': SHA, 'last_tag': '1.4.0'}],
        )
        self.assertEqual(
            self.api.bodies, [self._promotion('1.6.0', '- Add things')]
        )
        output = run['steps']['ship']['output']
        self.assertEqual((output['tag'], output['degraded']), ('1.6.0', False))

    async def test_draft_bumps_from_the_newest_tag(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        self.api.latest_tag = '1.5.0'
        run = await self._drive(await self._promote())
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(
            self.api.drafts,
            [{'base_sha': '1.5.0', 'head_sha': SHA, 'last_tag': '1.5.0'}],
        )

    async def test_drafted_tag_that_exists_is_refused(self) -> None:
        await self._deployed(
            ('1.4.0', 'c140', 'success', '2026-02-01'),
            ('1.3.0', 'c130', 'success', '2026-03-01'),
        )
        self.api.draft = {**self.api.draft, 'version': '1.4.0'}
        run = await self._drive(await self._promote())
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            (ship['output']['status'], ship['output']['error']),
            ('refused', 'tag_exists: 1.4.0'),
        )
        self.assertEqual(self.api.bodies, [])

    async def test_tagged_commit_is_refused(self) -> None:
        await self._released('2.0.0', SHA[:7])
        run = await self._drive(await self._promote())
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            ship['output']['error'], 'commit_already_tagged: 2.0.0'
        )
        self.assertEqual(self.api.bodies, [])

    async def test_given_tag_gets_drafted_notes(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        run = await self._drive(await self._promote(tag='1.9.0'))
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(
            self.api.bodies, [self._promotion('1.9.0', '- Add things')]
        )

    async def test_failed_build_does_not_hold_the_next_tag(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        await self._failed_build('1.5.0', SHA[:7])
        self.api.latest_tag = '1.4.0'
        run = await self._drive(await self._promote())
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual([d['last_tag'] for d in self.api.drafts], ['1.5.0'])
        self.assertEqual(
            self.api.bodies, [self._promotion('1.6.0', '- Add things')]
        )

    async def test_given_notes_are_kept(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        run = await self._drive(await self._promote(release_notes='Mine.'))
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self.api.bodies, [self._promotion('1.6.0', 'Mine.')])

    async def test_given_tag_and_notes_are_not_drafted(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        run = await self._drive(
            await self._promote(tag='1.9.0', release_notes='Mine.')
        )
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self.api.drafts, [])
        self.assertEqual(self.api.bodies, [self._promotion('1.9.0', 'Mine.')])

    async def test_commit_with_several_tags_is_refused(self) -> None:
        await self._released('2.0.0', SHA[:7])
        await self._released('2.0.1', SHA[:7])
        run = await self._drive(await self._promote())
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            ship['output']['error'], 'commit_has_several_tags: 2.0.0, 2.0.1'
        )
        self.assertEqual(self.api.bodies, [])

    async def test_refused_draft_is_refused(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        original = FakeApi.__call__

        def disabled(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.url.path.endswith('/draft-release-notes'):
                return httpx.Response(
                    409, json={'detail': 'Delivery is disabled.'}
                )
            return original(api, request)

        run_id = await self._promote()
        with mock.patch.object(FakeApi, '__call__', disabled):
            run = await self._drive(run_id)
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(ship['output']['error'], 'Delivery is disabled.')
        self.assertEqual(self.api.bodies, [])

    async def test_degraded_draft_is_reported(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        self.api.draft = {**self.api.draft, 'degraded': True}
        run = await self._drive(await self._promote())
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertTrue(run['steps']['ship']['output']['degraded'])

    async def test_retry_does_not_draft_again(self) -> None:
        await self._deployed(('1.4.0', 'c140', 'success', '2026-02-01'))
        original = FakeApi.__call__
        posts: list[str] = []

        def flaky(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.method == 'POST' and request.url.path.endswith(
                '/deployments'
            ):
                posts.append(request.url.path)
                if len(posts) == 1:
                    return httpx.Response(503, json={'detail': 'down'})
            return original(api, request)

        run_id = await self._promote()
        with (
            mock.patch.object(FakeApi, '__call__', flaky),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(run['steps']['ship']['attempt'], 2)
        self.assertEqual(len(posts), 2)
        self.assertEqual(len(self.api.drafts), 1)
        self.assertEqual(
            self.api.bodies, [self._promotion('1.6.0', '- Add things')]
        )

    async def test_first_release_drafts_from_history(self) -> None:
        # A failed deployment is not a release the environment runs.
        await self._deployed(('1.5.0', 'c150', 'failed', '2026-03-01'))
        run = await self._drive(await self._promote())
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(
            self.api.drafts,
            [{'base_sha': '', 'head_sha': SHA, 'last_tag': None}],
        )
        self.assertEqual(
            self.api.bodies, [self._promotion('1.6.0', '- Add things')]
        )

    def _status(
        self,
        status: str,
        tag: str = '1.4.0',
        error: str | None = None,
        artifact: str = 'a1',
    ) -> dict[str, typing.Any]:
        return {
            'status': status,
            'tag': tag,
            'committish': '0123abc',
            'environment': self.env,
            'from_environment': 'testing',
            'artifact_run_id': artifact,
            'deployment_run_id': 'd1',
            'error': error,
        }

    def _status_polls(self) -> int:
        return sum(p.endswith('/promote-status') for p in self.api.paths)

    async def test_release_workflow_is_followed_to_success(self) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_statuses = [
            self._status('building'),
            self._status('deploying'),
            self._status('success'),
        ]
        run = await self._drive(
            await self._promote(tag='1.4.0', release_notes='Notes.')
        )
        self.assertEqual(run['status'], 'succeeded', run['error'])
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('succeeded', 0))
        self.assertEqual(
            ship['output'],
            {
                'deployment_id': 'a1',
                'deployment_run_id': 'd1',
                'status': 'success',
                'tag': '1.4.0',
                'release_notes': 'Notes.',
                'degraded': False,
                'error': None,
            },
        )
        self.assertEqual(self._status_polls(), 3)
        self.assertEqual(self.api.dispatches, 1)

    async def test_release_workflow_failures_take_failed(self) -> None:
        self.api.promote_phase = 'building'
        for status in ('build_failed', 'deploy_failed', 'failed'):
            with self.subTest(status):
                self.api.dispatches = 0
                self.api.promote_statuses = [
                    self._status(status, error='Boom.')
                ]
                run = await self._drive(
                    await self._promote(tag='1.4.0', release_notes='Notes.')
                )
                ship = run['steps']['ship']
                self.assertEqual((ship['status'], ship['port']), ('failed', 1))
                self.assertEqual(ship['output']['status'], status)
                self.assertEqual(ship['output']['error'], f'{status}: Boom.')

    async def test_the_status_of_another_build_is_skipped(self) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_statuses = [
            self._status('deploying', tag='1.5.0', artifact='a9'),
            self._status('success', tag='1.5.0', artifact='a9'),
            self._status('success'),
        ]
        run = await self._drive(
            await self._promote(tag='1.4.0', release_notes='Notes.')
        )
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('succeeded', 0))
        self.assertEqual(self._status_polls(), 3)

    async def test_deployment_tells_the_end_under_another_build(
        self,
    ) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_statuses = [
            self._status('deploying', tag='1.5.0', artifact='a9')
        ]
        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        await self._drive(run_id, until=lambda _: self._status_polls() >= 1)
        # Only now: a Release with the tag before the cut is refused.
        await self._deployed(('1.4.0', SHA[:7], 'success', '2026-04-01'))
        run = await self._drive(run_id)
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('succeeded', 0))
        self.assertEqual(
            (ship['output']['deployment_id'], ship['output']['tag']),
            ('a1', '1.4.0'),
        )

    async def test_failed_rollout_under_another_build(self) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_statuses = [
            self._status('deploying', tag='1.5.0', artifact='a9')
        ]
        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        await self._drive(run_id, until=lambda _: self._status_polls() >= 1)
        await self._deployed(('1.4.0', SHA[:7], 'failed', '2026-04-01'))
        run = await self._drive(run_id)
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(ship['output']['error'], 'deployment_failed')

    async def test_failed_build_under_another_build(self) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_statuses = [
            self._status('deploying', tag='1.5.0', artifact='a9')
        ]
        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        await self._drive(run_id, until=lambda _: self._status_polls() >= 1)
        await self._failed_build('1.4.0', SHA[:7])
        run = await self._drive(run_id)
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(ship['output']['error'], 'build_failed')

    async def test_unwatched_build_fails_at_once(self) -> None:
        self.api.promote_phase = 'building'
        self.api.promote_watched = False
        run = await self._drive(
            await self._promote(tag='1.4.0', release_notes='Notes.')
        )
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(ship['output']['error'], 'promote_not_watched')
        self.assertEqual(ship['output']['deployment_id'], 'a1')
        self.assertEqual(self._status_polls(), 0)

    async def test_legacy_path_follows_the_run(self) -> None:
        original = FakeApi.__call__

        def failing(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if '/runs/' in request.url.path:
                return httpx.Response(
                    200, json={'run_id': 'r1', 'status': 'failure'}
                )
            return original(api, request)

        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        with mock.patch.object(FakeApi, '__call__', failing):
            run = await self._drive(run_id)
        ship = run['steps']['ship']
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            ship['output'],
            {
                'deployment_id': 'r1',
                'deployment_run_id': 'r1',
                'status': 'failure',
                'tag': '1.4.0',
                'release_notes': 'Notes.',
                'degraded': False,
                'error': 'deployment_failure',
            },
        )
        self.assertEqual(self._status_polls(), 0)

    async def _drive_answered(
        self, response: httpx.Response
    ) -> dict[str, typing.Any]:
        """Drive a tagged promote whose POST gets ``response``."""
        original = FakeApi.__call__

        def answer(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.method == 'POST' and request.url.path.endswith(
                '/deployments'
            ):
                api.dispatches += 1
                return response
            return original(api, request)

        run_id = await self._promote(tag='1.4.0', release_notes='Notes.')
        with mock.patch.object(FakeApi, '__call__', answer):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])
        return run['steps']['ship']

    async def test_conflict_is_refused(self) -> None:
        for status, detail in (
            (409, "Release '1.4.0' is blocked and cannot be deployed"),
            (
                409,
                'Release 1.4.0 is already building; wait for it to finish '
                'before you promote it again.',
            ),
            (
                409,
                'CI failed for commit 0123abc. Review the failing checks '
                'before you promote it.',
            ),
            (400, "Environment 'staging' cannot be promoted to."),
            (404, 'Environment not found'),
        ):
            with self.subTest(detail):
                self.api.dispatches = 0
                ship = await self._drive_answered(
                    httpx.Response(status, json={'detail': detail})
                )
                self.assertEqual((ship['status'], ship['port']), ('failed', 1))
                self.assertEqual(ship['attempt'], 1)
                self.assertEqual(
                    ship['output'],
                    {
                        'deployment_id': '',
                        'deployment_run_id': None,
                        'status': 'refused',
                        'tag': '1.4.0',
                        'release_notes': 'Notes.',
                        'degraded': False,
                        'error': detail,
                    },
                )
                self.assertEqual(self.api.dispatches, 1)

    async def test_autonomy_refusal_is_refused(self) -> None:
        ship = await self._drive_answered(
            httpx.Response(
                403,
                json={
                    'detail': {
                        'error': 'environment_not_autonomous',
                        'message': 'Staging does not allow it.',
                    }
                },
            )
        )
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            ship['output']['error'],
            'environment_not_autonomous: Staging does not allow it.',
        )

    async def test_unrecorded_promote_fails(self) -> None:
        ship = await self._drive_answered(
            httpx.Response(
                202,
                json={
                    'run': {'run_id': '', 'status': 'queued'},
                    'plugin_id': 'p',
                    'plugin_slug': 'github',
                    'recorded': False,
                    'tag': '1.4.0',
                    'warning': 'trigger_deployment failed: boom',
                },
            )
        )
        self.assertEqual((ship['status'], ship['port']), ('failed', 1))
        self.assertEqual(
            ship['output']['error'], 'trigger_deployment failed: boom'
        )
        self.assertEqual(ship['attempt'], 1)

    async def test_errors_without_a_reason_stay_errors(self) -> None:
        for response, code in (
            (httpx.Response(403, json={'detail': 'Forbidden'}), 'forbidden'),
            (httpx.Response(422, json={'detail': 'bad'}), 'http_422'),
            (
                httpx.Response(
                    409, json={'detail': {'error': 'outcome_unknown'}}
                ),
                'outcome_unknown',
            ),
        ):
            with self.subTest(code):
                ship = await self._drive_answered(response)
                self.assertEqual(
                    (ship['status'], ship['port'], ship['error']),
                    ('failed', 1, code),
                )
                self.assertIsNone(ship['output'])
                self.assertEqual(ship['attempt'], 1)


class WaitTestCase(EngineTestCase):
    async def _hold(self, hold: str) -> dict[str, typing.Any]:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '{{ trigger.hold }}'}),
            ],
            [_edge('start', 'hold')],
        )
        return await self._drive(
            await self._start(workflow_id, payload={'hold': hold})
        )

    async def test_duration_from_the_trigger(self) -> None:
        run = await self._hold('1s')
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(run['steps']['hold']['output'], {'waited_seconds': 1})

    async def test_rendered_value_that_is_not_a_duration(self) -> None:
        for hold in (
            'soon',
            '{{ trigger.other }}',
            '999999999999d',
            '9' * 4301 + 'd',
        ):
            with self.subTest(hold):
                hold_step = (await self._hold(hold))['steps']['hold']
                self.assertEqual(
                    (hold_step['status'], hold_step['error']),
                    ('failed', 'invalid_params'),
                )
                self.assertEqual(hold_step['attempt'], 1)


class TimeoutTestCase(EngineTestCase):
    async def test_max_run_time(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1h'}),
            ],
            [_edge('start', 'hold')],
            {'max_run_time_seconds': 1},
        )
        run_id = await self._start(workflow_id)
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertEqual(run['steps']['hold']['status'], 'cancelled')

    async def test_max_run_time_counts_from_the_start(self) -> None:
        # A run that waited in the concurrency queue for longer than its
        # limit still runs: the limit counts from the start, not from
        # the trigger (follow-up runs that queued behind other runs of
        # their repository timed out the moment they started).
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1s'}),
            ],
            [_edge('start', 'hold')],
            {'max_run_time_seconds': 60},
        )
        run_id = await self._start(workflow_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs'
                " SET created_at = NOW() - INTERVAL '2 hours'"
                ' WHERE id = %s',
                (run_id,),
            )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run['error'])


class TicketFailureNoticeTestCase(EngineTestCase):
    """``notify_ticket_on_failure`` comments on the ticket that started
    a run that failed or timed out."""

    async def _ticket_run(
        self,
        settings_: dict[str, typing.Any],
        origin_kind: str = 'ticket_state_changed',
        hold: str = '1h',
    ) -> uuid.UUID:
        """Start a run that waits ``hold``, from a ticket unless
        ``origin_kind`` says otherwise."""
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': hold}),
            ],
            [_edge('start', 'hold')],
            settings_,
        )
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='start',
                origin_kind=origin_kind,
                origin_id=str(uuid.uuid4()),
                origin={'kind': origin_kind, 'task_id': 'T-1'},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        return row['id']

    async def test_timed_out_run_tells_the_ticket(self) -> None:
        run_id = await self._ticket_run(
            {'max_run_time_seconds': 1, 'notify_ticket_on_failure': True}
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertEqual(
            [p.rsplit('/', 2)[1:] for p in self.api.ticket_notices],
            [[str(run_id), 'ticket-failure-notice']],
        )
        self.assertIn(f'{run_id}/ticket-failure-notice', self.api.by_key)
        # A timed out run never told the owner team, and still does not.
        self.assertEqual(self.api.emails, [])

    async def test_failed_run_tells_the_ticket(self) -> None:
        # A duration that is not valid fails the step: no Failed edge.
        run_id = await self._ticket_run(
            {'notify_ticket_on_failure': True}, hold='soon'
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(len(self.api.ticket_notices), 1)
        # The owner team policy is unchanged.
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )

    async def test_removed_step_type_tells_the_ticket(self) -> None:
        run_id = await self._ticket_run({'notify_ticket_on_failure': True})
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions AS v'
                " SET graph = jsonb_set(v.graph, '{nodes,1,type}',"
                ' \'"gone.step"\') FROM workflow_runtime.runs AS r'
                ' WHERE r.id = %s AND v.workflow_id = r.workflow_id',
                (run_id,),
            )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'unknown_type:gone.step')
        self.assertEqual(len(self.api.ticket_notices), 1)

    async def test_setting_off(self) -> None:
        run_id = await self._ticket_run({'max_run_time_seconds': 1})
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertEqual(self.api.ticket_notices, [])

    async def test_run_not_started_by_a_ticket(self) -> None:
        run_id = await self._ticket_run(
            {'max_run_time_seconds': 1, 'notify_ticket_on_failure': True},
            origin_kind='webhook',
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertEqual(self.api.ticket_notices, [])

    async def test_refused_notice_does_not_block_the_close(self) -> None:
        original = FakeApi.__call__

        def refusing(
            api: FakeApi, request: httpx.Request
        ) -> httpx.Response | abc.Awaitable[httpx.Response]:
            if request.url.path.endswith('/ticket-failure-notice'):
                return httpx.Response(409, json={'detail': 'no'})
            return original(api, request)

        run_id = await self._ticket_run(
            {'max_run_time_seconds': 1, 'notify_ticket_on_failure': True}
        )
        with (
            mock.patch.object(FakeApi, '__call__', refusing),
            self.assertLogs(engine.LOGGER, 'WARNING') as logs,
        ):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertIn('Could not tell the ticket', logs.output[0])


class SearchLogsStepTestCase(EngineTestCase):
    async def test_output_feeds_the_next_step(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'logs',
                    'search_logs',
                    {
                        'project_id': 'proj-1',
                        'environments': ['production', 'staging'],
                        'start_time': '2026-01-01T00:00:00Z',
                        'limit': 50,
                        'filters': ['service:eq:api'],
                        'levels': ['ERROR', 'WARN'],
                        'source': '',
                    },
                ),
                _node(
                    'check',
                    'condition',
                    {
                        'conditions': [
                            {
                                'a': '{{ logs.total }}',
                                'operator': 'greater_than',
                                'b': '0',
                            }
                        ]
                    },
                ),
            ],
            [_edge('start', 'logs'), _edge('logs', 'check')],
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertIn(
            (
                'GET',
                f'/organizations/{self.org}/projects/proj-1/logs/'
                '?environment=production&environment=staging'
                '&start_time=2026-01-01T00%3A00%3A00Z&limit=50'
                '&filter=service%3Aeq%3Aapi&level=ERROR&level=WARN',
            ),
            self.api.requests,
        )
        output = run['steps']['logs']['output']
        self.assertEqual(output['entries'][0]['message'], 'sample')
        self.assertEqual(output['next_cursor'], 'c2')
        self.assertEqual(run['steps']['check']['port'], 0)

    async def test_empty_values_take_the_default(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'logs',
                    'search_logs',
                    {
                        'project_id': 'proj-1',
                        'environments': '{{ trigger.envs }}',
                        'limit': '{{ trigger.limit }}',
                    },
                ),
            ],
            [_edge('start', 'logs')],
        )
        run = await self._drive(
            await self._start(workflow_id, {'envs': '', 'limit': ''})
        )
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertIn(
            (
                'GET',
                f'/organizations/{self.org}/projects/proj-1/logs/?limit=100',
            ),
            self.api.requests,
        )


class AgentStepTestCase(EngineTestCase):
    """The agent step, with the real agent task routes and store.

    The fake imbi-api passes the agent task calls to the route
    functions of imbi-api, so the step makes real ADR 0020 tasks. The
    test closes a task with the store, as the harness routes do.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.config.agent_poll_seconds = 1
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.addAsyncCleanup(self._cleanup_tasks)
        self.agent_id = f'agent-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (a:Agent {{id: {id}, slug: {id}, name: 'Fixer',
                              enabled: true, settings: '{{}}',
                              version: 2, org_id: {org}}})
            CREATE (a)-[:BELONGS_TO]->(o)
            RETURN a.id AS id
            """,
            {'org': self.org, 'id': self.agent_id},
            ['id'],
        )
        self.engine_auth = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        #: Status codes to answer instead of the next agent task calls,
        #: after the route ran.
        self.fail_with: list[int] = []
        #: A status code that every cancel call gets, when set.
        self.fail_cancel: int | None = None
        self.api.agent = self._agent_route

    async def _cleanup_tasks(self) -> None:
        await self.graph.execute(
            """
            MATCH (a:Agent {{id: {id}}})
            OPTIONAL MATCH (a)-[:ACTS_AS]->(s:ServiceAccount)
            DETACH DELETE s, a
            RETURN 1 AS ok
            """,
            {'id': self.agent_id},
            ['ok'],
        )
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.tickets WHERE organization_id = %s',
                (self.org,),
            )
            await conn.execute(
                'DELETE FROM tickets.ticket_id_sequences'
                ' WHERE organization_id = %s',
                (self.org,),
            )
        await self.task_pool.close()

    async def _agent_route(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split('/')
        # /organizations/{org}/workflows/{slug}/runs/{run}/steps/{node}/...
        org, slug, run_id, node_id = parts[2], parts[4], parts[6], parts[8]
        args: dict[str, typing.Any] = {
            'org_id': self.org,
            'slug': slug,
            'run_id': uuid.UUID(run_id),
            'node_id': node_id,
            'store': self.definitions,
            'runs': self.runs,
            'tasks': self.tasks,
            'auth': self.engine_auth,
        }
        try:
            if parts[-1] == 'cancel' and self.fail_cancel:
                return httpx.Response(self.fail_cancel, json={})
            if parts[-1] == 'cancel':
                await workflow_runs.cancel_step_agent_task(**args)
                response = httpx.Response(204)
            else:
                body = await workflow_runs.step_agent_task(
                    org_slug=org, db=self.graph, **args
                )
                response = httpx.Response(200, json=body)
        except fastapi.HTTPException as e:
            response = httpx.Response(e.status_code, json={'detail': e.detail})
        if self.fail_with:
            return httpx.Response(self.fail_with.pop(0), json={})
        return response

    async def _agent_workflow(self, **ask: typing.Any) -> uuid.UUID:
        """``ask`` sets node fields of the agent step, such as retries."""
        return await self._workflow(
            [
                _node(
                    'start',
                    'manual',
                    {'inputs': [{'name': 'version', 'type': 'string'}]},
                ),
                _node(
                    'ask',
                    'agent',
                    {
                        'agent_id': self.agent_id,
                        'instruction': 'Check {{ trigger.version }}.',
                    },
                )
                | ask,
                _node('ok', 'wait', {'duration': '1s'}),
                _node('bad', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'ask'),
                _edge('ask', 'ok', 0),
                _edge('ask', 'bad', 1),
            ],
        )

    async def _task(self, run_id: uuid.UUID) -> dict[str, typing.Any]:
        """Tick until the agent step has its task; return the task."""
        run = await self._drive(
            run_id,
            until=lambda r: 'task_id'
            in r['steps'].get('ask', {}).get('state', {}),
        )
        task = await self.tasks.get(
            self.org, run['steps']['ask']['state']['task_id']
        )
        assert task is not None
        return task

    async def _org_tasks(self) -> list[dict[str, typing.Any]]:
        async with (
            self.task_pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(
                'SELECT * FROM tickets.tickets WHERE organization_id = %s',
                (self.org,),
            )
            return await cur.fetchall()

    def _agent(self) -> tickets.Actor:
        return tickets.Actor('agent', self.agent_id, 'harness')

    async def _create_ticket_route(
        self, request: httpx.Request
    ) -> httpx.Response:
        parts = request.url.path.split('/')
        try:
            body = await workflow_runs.create_step_ticket(
                org_slug=parts[2],
                org_id=self.org,
                slug=parts[4],
                run_id=uuid.UUID(parts[6]),
                node_id=parts[8],
                db=self.graph,
                store=self.definitions,
                runs=self.runs,
                tasks=self.tasks,
                auth=self.engine_auth,
            )
        except fastapi.HTTPException as e:
            return httpx.Response(e.status_code, json={'detail': e.detail})
        return httpx.Response(200, json=body)

    async def test_parent_ticket_that_renders_to_nothing_is_no_parent(
        self,
    ) -> None:
        workflow_id = await self._agent_workflow(
            params={
                'agent_id': self.agent_id,
                'instruction': 'Go.',
                'parent_ticket': '{{ trigger.task_id }}',
            }
        )
        for payload in ({'task_id': ''}, {}):
            with self.subTest(payload=payload):
                task = await self._task(
                    await self._start(workflow_id, payload)
                )
                self.assertIsNone(task['parent_id'])

    async def test_schedule_creates_a_root_for_an_agent_step(self) -> None:
        self.api.create_ticket = self._create_ticket_route
        workflow_id = await self._workflow(
            [
                _node('start', 'schedule', {'cron': '0 9 * * *'}),
                _node(
                    'make',
                    'create_ticket',
                    {
                        'title': 'Audit {{ trigger.fired_at }}',
                        'description': 'Check the services.',
                        'labels': ['audit'],
                    },
                ),
                _node(
                    'ask',
                    'agent',
                    {
                        'agent_id': self.agent_id,
                        'instruction': 'Audit for {{ make.task_id }}.',
                        'parent_ticket': '{{ make.task_id }}',
                    },
                ),
            ],
            [_edge('start', 'make'), _edge('make', 'ask')],
        )
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='start',
                origin_kind='schedule',
                origin_id='sched-1',
                origin={'kind': 'schedule', 'scheduled_task_id': 'sched-1'},
                idempotency_key=None,
                payload={'fired_at': '2026-12-01'},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        run_id = row['id']
        child = await self._task(run_id)
        run = await self._run(run_id)
        make = run['steps']['make']
        self.assertEqual((make['status'], make['port']), ('succeeded', 0))
        root = await self.tasks.get(self.org, make['output']['task_id'])
        assert root is not None
        self.assertEqual(root['title'], 'Audit 2026-12-01')
        self.assertEqual(
            (root['status'], root['owner'], root['assignee']),
            ('open', self.email, self.email),
        )
        self.assertEqual(
            (root['origin_kind'], root['origin_id']), ('schedule', 'sched-1')
        )
        self.assertEqual(root['idempotency_key'], f'{run_id}:make')
        self.assertEqual(child['parent_id'], root['id'])
        self.assertEqual(
            child['description'], f'Audit for {root["short_id"]}.'
        )
        await self.tasks.set_outcome(
            self.org, child['short_id'], 'done_acted', None, self._agent()
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        # The root outlives the run: nothing cancels or closes it.
        orphans = await self.runs.orphan_agent_tasks()
        self.assertEqual(
            [t for t in orphans if t['organization_id'] == self.org], []
        )
        root = await self.tasks.get(self.org, root['short_id'])
        assert root is not None
        self.assertEqual((root['status'], root['control']), ('open', 'run'))

    async def test_create_ticket_refusal_takes_failed(self) -> None:
        self.api.create_ticket = self._create_ticket_route
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'make',
                    'create_ticket',
                    {
                        'title': 'T',
                        'description': 'D',
                        'owner': 'nobody@example.com',
                    },
                ),
            ],
            [_edge('start', 'make')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'succeeded', run)
        make = run['steps']['make']
        self.assertEqual(make['port'], 1)
        self.assertEqual(make['output']['error'], 'owner_not_member')
        self.assertEqual(await self._org_tasks(), [])

    async def test_task_done_takes_succeeded(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1.2'}
        )
        task = await self._task(run_id)
        self.assertEqual(task['status'], 'queued')
        self.assertEqual(task['description'], 'Check 1.2.')
        self.assertEqual(task['title'], 'Deploy guard: Ask')
        self.assertEqual(task['owner'], self.email)
        self.assertEqual(task['agent_version'], 2)
        self.assertEqual(task['idempotency_key'], f'{run_id}:ask')
        self.assertEqual(
            (task['origin_kind'], task['origin_id']), ('human', self.email)
        )
        self.assertEqual(
            task['origin'],
            {
                'kind': 'human',
                'workflow_run_id': str(run_id),
                'node_key': 'ask',
            },
        )
        await self.tasks.reply(
            self.org, task['short_id'], 'Version 1.2 is fine.', self._agent()
        )
        await self.tasks.set_outcome(
            self.org, task['short_id'], 'done_acted', None, self._agent()
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        ask = run['steps']['ask']
        self.assertEqual(
            (ask['status'], ask['port'], ask['attempt']), ('succeeded', 0, 1)
        )
        self.assertEqual(
            ask['output'],
            {
                'task_id': task['short_id'],
                'outcome': 'done_acted',
                'reason': None,
                'summary': 'Version 1.2 is fine.',
                'result': None,
                'title': 'Deploy guard: Ask',
                'url': None,
                'project': None,
                'agent': self.agent_id,
                'cost_usd': 0.0,
                'type': 'task',
                'priority': 'normal',
                'due_date': None,
                'labels': [],
                'roles': {},
                'team': None,
                'custom_fields': {},
                'project_types': [],
            },
        )
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'ask': 'succeeded',
                'ok': 'succeeded',
                'bad': 'skipped',
            },
        )
        self.assertEqual(len(await self._org_tasks()), 1)

    async def _structured_step(
        self, outcome: tickets.Outcome, reason: str | None
    ) -> dict[str, typing.Any]:
        """Return the agent step of a task that closes with ``outcome``
        and structured output."""
        fields = [
            {'name': 'subjects', 'type': 'array', 'items': 'string'},
            {'name': 'note', 'type': 'string', 'required': False},
        ]
        run_id = await self._start(
            await self._agent_workflow(
                params={
                    'agent_id': self.agent_id,
                    'instruction': 'Triage.',
                    'output_fields': fields,
                }
            ),
            {'version': '1'},
        )
        task = await self._task(run_id)
        self.assertEqual(task['output_schema']['required'], ['subjects'])
        await self.tasks.set_outcome(
            self.org,
            task['short_id'],
            outcome,
            reason,
            self._agent(),
            {'subjects': ['Hi']},
        )
        run = await self._drive(run_id)
        return run['steps']['ask']

    async def test_structured_output_is_the_result(self) -> None:
        ask = await self._structured_step('done_acted', None)
        self.assertEqual((ask['status'], ask['port']), ('succeeded', 0))
        self.assertEqual(
            ask['output']['result'], {'subjects': ['Hi'], 'note': None}
        )

    async def test_failed_outcome_has_no_result(self) -> None:
        ask = await self._structured_step('failed_external', 'ci_down')
        self.assertEqual((ask['status'], ask['port']), ('failed', 1))
        self.assertIsNone(ask['output']['result'])

    async def test_failed_outcome_takes_failed(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        task = await self._task(run_id)
        await self.tasks.set_outcome(
            self.org,
            task['short_id'],
            'failed_external',
            'ci_down',
            self._agent(),
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        ask = run['steps']['ask']
        self.assertEqual((ask['status'], ask['port']), ('failed', 1))
        self.assertEqual(ask['output']['reason'], 'ci_down')
        # No text turn: the summary is the outcome reason.
        self.assertEqual(ask['output']['summary'], 'ci_down')
        self.assertEqual(run['steps']['ok']['status'], 'skipped')
        self.assertEqual(run['steps']['bad']['status'], 'succeeded')

    async def test_cancel_run_cancels_task(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        task = await self._task(run_id)
        self.assertTrue(await self.runs.cancel(run_id))
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(run['steps']['ask']['status'], 'cancelled')
        closed = await self.tasks.get(self.org, task['short_id'])
        assert closed is not None
        self.assertEqual(closed['control'], 'cancel')
        # No harness session is open, so the cancel closes it at once.
        self.assertEqual(
            (closed['status'], closed['outcome']),
            ('closed', 'cancelled_by_human'),
        )

    async def test_retry_does_not_make_a_second_task(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        # The first call makes the task, and its answer is lost.
        self.fail_with = [503]
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            task = await self._task(run_id)
        run = await self._run(run_id)
        self.assertEqual(run['steps']['ask']['attempt'], 2)
        self.assertEqual(len(await self._org_tasks()), 1)
        # A retry keeps the task open.
        self.assertEqual(task['control'], 'run')
        await self.tasks.set_outcome(
            self.org, task['short_id'], 'done_acted', None, self._agent()
        )
        run = await self._drive(run_id)
        self.assertEqual(
            run['steps']['ask']['output']['task_id'], task['short_id']
        )
        self.assertEqual(len(await self._org_tasks()), 1)

    async def test_step_timeout_cancels_the_task(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(timeout_seconds=1, retries=0),
            {'version': '1'},
        )
        task = await self._task(run_id)
        await asyncio.sleep(1.1)
        run = await self._drive(run_id)
        ask = run['steps']['ask']
        self.assertEqual(
            (ask['status'], ask['error'], ask['port']),
            ('failed', 'timeout', 1),
        )
        closed = await self.tasks.get(self.org, task['short_id'])
        assert closed is not None
        self.assertEqual(
            (closed['control'], closed['status'], closed['outcome']),
            ('cancel', 'closed', 'cancelled_by_human'),
        )
        self.assertEqual(len(await self._org_tasks()), 1)

    async def _control(self, short_id: str) -> tuple[str, str]:
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        return task['control'], task['status']

    async def test_failed_cancel_at_close_is_reconciled(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        task = await self._task(run_id)
        self.fail_cancel = 503
        self.assertTrue(await self.runs.cancel(run_id))
        run = await self._drive(run_id)
        # The run closes although the cancel call failed.
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(
            await self._control(task['short_id']), ('run', 'queued')
        )
        await sweeper.cancel_orphan_agent_tasks(self.runs, self.tasks)
        self.assertEqual(
            await self._control(task['short_id']), ('cancel', 'closed')
        )

    async def test_failed_cancel_at_step_failure_is_reconciled(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(timeout_seconds=1, retries=0),
            {'version': '1'},
        )
        task = await self._task(run_id)
        self.fail_cancel = 403
        await asyncio.sleep(1.1)
        run = await self._drive(run_id)
        self.assertEqual(run['steps']['ask']['status'], 'failed')
        self.assertEqual(
            await self._control(task['short_id']), ('run', 'queued')
        )
        await sweeper.cancel_orphan_agent_tasks(self.runs, self.tasks)
        self.assertEqual(
            await self._control(task['short_id']), ('cancel', 'closed')
        )

    async def test_reconcile_keeps_a_running_step_task(self) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        task = await self._task(run_id)
        await sweeper.cancel_orphan_agent_tasks(self.runs, self.tasks)
        self.assertEqual(
            await self._control(task['short_id']), ('run', 'queued')
        )

    async def test_reconcile_keeps_a_task_reopened_after_the_run(
        self,
    ) -> None:
        run_id = await self._start(
            await self._agent_workflow(), {'version': '1'}
        )
        task = await self._task(run_id)
        await self.tasks.set_outcome(
            self.org, task['short_id'], 'done_acted', None, self._agent()
        )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded')
        await self.tasks.reopen(
            self.org,
            task['short_id'],
            'Try again',
            tickets.Actor('human', self.email, 'api'),
            tickets.HandOff(
                'agent',
                agent_id=task['agent_id'],
                agent_version=task['agent_version'],
                prompt_version=task['prompt_version'],
                service_account_id=task['service_account_id'],
                budget=task['budget'],
            ),
        )
        await sweeper.cancel_orphan_agent_tasks(self.runs, self.tasks)
        self.assertEqual(
            await self._control(task['short_id']), ('run', 'queued')
        )


class RunWorkflowStepTestCase(EngineTestCase):
    """The run workflow step, with a fake of imbi-api's child run routes.

    The fake starts a real run of the target workflow with the key
    ``<run_id>:<node_key>``, so the step reads the status of the child
    run from ``workflow_runtime``. The child run holds in a long wait,
    and a test closes it by setting its status.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.config.run_workflow_poll_seconds = 1
        self.target_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node('hold', 'wait', {'duration': '1h'}),
            ],
            [_edge('start', 'hold')],
        )
        self.target = self.slug
        #: The status code and error code that refuse the next create.
        self.refusal: tuple[int, str] | None = None
        #: Answers of the create that are lost after the route ran.
        self.lost: list[int] = []
        #: The node ids of the create calls.
        self.creates: list[str] = []
        #: The node ids of the cancel calls.
        self.cancels: list[str] = []
        #: Whether the route writes the child run ``skipped``, as a
        #: duplicate.
        self.duplicate = False
        self.api.run_workflow = self._route

    async def _route(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split('/')
        run_id = parts[parts.index('runs') + 1]
        node_id = parts[parts.index('steps') + 1]
        if parts[-1] == 'cancel':
            self.cancels.append(node_id)
            return httpx.Response(204)
        self.creates.append(node_id)
        if self.refusal is not None:
            status, code = self.refusal
            return httpx.Response(
                status, json={'detail': {'error': code, 'retry': False}}
            )
        child, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=self.target_id,
                version=1,
                trigger_node_id='start',
                origin_kind='workflow',
                origin_id=run_id,
                origin={'parent_run_id': run_id},
                idempotency_key=f'{run_id}:{node_id}',
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        if self.duplicate:
            await self._close_child(str(child['id']), 'skipped')
            child = {**child, 'status': 'skipped'}
        if self.lost:
            return httpx.Response(self.lost.pop(0), json={})
        return httpx.Response(
            200,
            json={
                'workflow': self.target,
                'run_id': str(child['id']),
                'status': child['status'],
            },
        )

    async def _parent(
        self,
        wait: bool = True,
        settings_: dict[str, typing.Any] | None = None,
        inputs: dict[str, typing.Any] | None = None,
        **go: typing.Any,
    ) -> uuid.UUID:
        """``go`` sets node fields of the run workflow step."""
        return await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'go',
                    'run_workflow',
                    {
                        'workflow': self.target,
                        'inputs': inputs or {},
                        'wait': wait,
                    },
                )
                | go,
                _node('ok', 'wait', {'duration': '1s'}),
                _node('bad', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'go'),
                _edge('go', 'ok', 0),
                _edge('go', 'bad', 1),
            ],
            settings_,
        )

    async def _children(self) -> list[dict[str, typing.Any]]:
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(
                'SELECT * FROM workflow_runtime.runs WHERE workflow_id = %s',
                (self.target_id,),
            )
            return await cur.fetchall()

    async def _waiting(
        self, run_id: uuid.UUID, runner: engine.Engine | None = None
    ) -> str:
        """Tick until the step waits on its child run; return its id."""
        run = await self._drive(
            run_id,
            until=lambda r: 'run_id'
            in r['steps'].get('go', {}).get('state', {}),
            runner=runner,
        )
        return str(run['steps']['go']['state']['run_id'])

    async def _close_child(self, child_id: str, status: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s,'
                ' closed_at = NOW() WHERE id = %s',
                (status, child_id),
            )

    async def test_no_wait_takes_succeeded_once_the_child_exists(
        self,
    ) -> None:
        run_id = await self._start(await self._parent(wait=False))
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        go = run['steps']['go']
        (child,) = await self._children()
        self.assertEqual((go['status'], go['port']), ('succeeded', 0))
        self.assertEqual(
            go['output'],
            {
                'workflow': self.target,
                'run_id': str(child['id']),
                'status': 'queued',
            },
        )
        self.assertEqual(run['steps']['bad']['status'], 'skipped')

    async def test_no_wait_retry_outputs_queued_for_a_closed_child(
        self,
    ) -> None:
        run_id = await self._start(await self._parent(wait=False))
        self.lost = [503]
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            await self._drive(
                run_id,
                until=lambda r: r['steps'].get('go', {}).get('attempt') == 2,
            )
            (child,) = await self._children()
            await self._close_child(str(child['id']), 'succeeded')
            run = await self._drive(run_id)
        go = run['steps']['go']
        self.assertEqual(
            (go['status'], go['attempt'], go['output']['status']),
            ('succeeded', 2, 'queued'),
        )

    async def test_no_wait_outputs_skipped_for_a_duplicate(self) -> None:
        self.duplicate = True
        run = await self._drive(
            await self._start(await self._parent(wait=False))
        )
        go = run['steps']['go']
        self.assertEqual(
            (go['status'], go['port'], go['output']['status']),
            ('succeeded', 0, 'skipped'),
        )

    async def test_skipped_duplicate_takes_succeeded(self) -> None:
        self.duplicate = True
        run = await self._drive(await self._start(await self._parent()))
        self.assertEqual(run['status'], 'succeeded', run)
        go = run['steps']['go']
        self.assertEqual(
            (go['status'], go['port'], go['output']['status']),
            ('succeeded', 0, 'skipped'),
        )
        self.assertEqual(run['steps']['bad']['status'], 'skipped')
        self.assertEqual(self.cancels, [])

    async def test_parent_does_not_cancel_a_child_it_does_not_wait_on(
        self,
    ) -> None:
        run_id = await self._start(await self._parent(wait=False, retries=0))
        # The child starts, and the step fails on the lost answer.
        self.lost = [503]
        run = await self._drive(run_id)
        go = run['steps']['go']
        self.assertEqual((go['status'], go['error']), ('failed', 'http_503'))
        self.assertEqual(len(await self._children()), 1)
        self.assertEqual(self.cancels, [])

    async def test_none_input_reaches_the_input_check_of_imbi_api(
        self,
    ) -> None:
        """imbi-api refuses a value of the wrong type."""
        workflow_id = await self._parent(
            inputs={'severity': '{{ trigger.severity }}'}
        )
        self.refusal = (422, 'invalid_inputs')
        run = await self._drive(
            await self._start(workflow_id, {'severity': None})
        )
        go = run['steps']['go']
        self.assertEqual(go['input']['inputs'], {'severity': None})
        self.assertEqual(
            (go['status'], go['error']), ('failed', 'invalid_inputs')
        )

    async def test_child_succeeded_takes_succeeded(self) -> None:
        run_id = await self._start(await self._parent())
        child_id = await self._waiting(run_id)
        run = await self._run(run_id)
        self.assertEqual(run['steps']['go']['status'], 'running')
        await self._close_child(child_id, 'succeeded')
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        go = run['steps']['go']
        self.assertEqual((go['status'], go['port']), ('succeeded', 0))
        self.assertEqual(
            go['output'],
            {
                'workflow': self.target,
                'run_id': child_id,
                'status': 'succeeded',
            },
        )
        self.assertEqual(run['steps']['bad']['status'], 'skipped')
        self.assertEqual(self.cancels, [])

    async def test_child_that_does_not_succeed_takes_failed(self) -> None:
        workflow_id = await self._parent()
        for status in ('failed', 'cancelled', 'timed_out'):
            with self.subTest(status=status):
                run_id = await self._start(workflow_id)
                child_id = await self._waiting(run_id)
                await self._close_child(child_id, status)
                run = await self._drive(run_id)
                self.assertEqual(run['status'], 'succeeded', run)
                go = run['steps']['go']
                self.assertEqual((go['status'], go['port']), ('failed', 1))
                self.assertEqual(go['output']['status'], status)
                self.assertEqual(run['steps']['ok']['status'], 'skipped')
                self.assertEqual(run['steps']['bad']['status'], 'succeeded')

    async def test_refused_create_fails_without_retry(self) -> None:
        workflow_id = await self._parent()
        for status, code in (
            (404, 'workflow_not_found'),
            (409, 'workflow_not_active'),
            (422, 'no_manual_trigger'),
            (422, 'invalid_inputs'),
            (403, 'forbidden'),
            (409, 'lineage_limit_reached'),
        ):
            with self.subTest(code=code):
                self.refusal = (status, code)
                run_id = await self._start(workflow_id)
                run = await self._drive(run_id)
                go = run['steps']['go']
                self.assertEqual(
                    (go['status'], go['error'], go['port'], go['attempt']),
                    ('failed', code, 1, 1),
                )
        self.assertEqual(await self._children(), [])

    async def test_retry_keeps_one_child(self) -> None:
        run_id = await self._start(await self._parent())
        # The first create starts the child, and its answer is lost.
        self.lost = [503]
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            child_id = await self._waiting(run_id)
        run = await self._run(run_id)
        self.assertEqual(run['steps']['go']['attempt'], 2)
        await self._close_child(child_id, 'succeeded')
        run = await self._drive(run_id)
        self.assertEqual(run['steps']['go']['output']['run_id'], child_id)
        self.assertEqual(
            [str(c['id']) for c in await self._children()], [child_id]
        )

    async def test_replay_of_a_cut_create_waits_on_the_same_child(
        self,
    ) -> None:
        """The process dies after the create, before the step stores
        the child run id: the next call creates again and gets it."""
        run_id = await self._start(await self._parent())
        await self._crash_on(run_id, 'go')
        (child,) = await self._children()
        other = self._engine('worker-b')
        child_id = await self._waiting(run_id, runner=other)
        self.assertEqual(child_id, str(child['id']))
        await self._close_child(child_id, 'succeeded')
        run = await self._drive(run_id, runner=other)
        go = run['steps']['go']
        self.assertEqual((go['status'], go['attempt']), ('succeeded', 1))
        self.assertEqual(go['output']['run_id'], child_id)
        self.assertEqual(self.creates, ['go', 'go'])
        self.assertEqual(len(await self._children()), 1)

    async def test_retried_create_of_a_closed_child_finishes_at_once(
        self,
    ) -> None:
        # A poll would wait an hour, past the end of _drive.
        self.config.run_workflow_poll_seconds = 3600
        workflow_id = await self._parent()
        for status, port in (('succeeded', 0), ('failed', 1)):
            with self.subTest(status=status):
                run_id = await self._start(workflow_id)
                self.lost = [503]
                with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
                    await self._drive(
                        run_id,
                        until=lambda r: r['steps'].get('go', {}).get('attempt')
                        == 2,
                    )
                    (child,) = [
                        c
                        for c in await self._children()
                        if c['origin_id'] == str(run_id)
                    ]
                    await self._close_child(str(child['id']), status)
                    run = await self._drive(run_id)
                go = run['steps']['go']
                self.assertEqual(
                    (go['port'], go['attempt'], go['output']['status']),
                    (port, 2, status),
                )

    async def test_output_after_a_retried_poll_has_only_the_child(
        self,
    ) -> None:
        run_id = await self._start(await self._parent())
        child_id = await self._waiting(run_id)
        await self._close_child(child_id, 'succeeded')
        runs = self.engine.steps.runs
        read = runs.run_status
        failures = [ConnectionError('lost')]

        async def flaky(organization_id: str, child: uuid.UUID) -> str | None:
            if failures:
                raise failures.pop()
            return await read(organization_id, child)

        with (
            mock.patch.object(runs, 'run_status', flaky),
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
        ):
            run = await self._drive(run_id)
        go = run['steps']['go']
        self.assertEqual(go['attempt'], 2)
        self.assertEqual(
            go['output'],
            {
                'workflow': self.target,
                'run_id': child_id,
                'status': 'succeeded',
            },
        )

    async def test_child_that_is_gone_fails_the_step(self) -> None:
        workflow_id = await self._parent()
        other_org = f'org-{uuid.uuid4().hex[:8]}'
        for change in (
            'DELETE FROM workflow_runtime.runs WHERE id = %s',
            'UPDATE workflow_runtime.runs SET organization_id = %s'
            ' WHERE id = %s',
        ):
            with self.subTest(change=change.split()[0]):
                run_id = await self._start(workflow_id)
                child_id = await self._waiting(run_id)
                self.addAsyncCleanup(self._delete_run, child_id)
                async with self.pool.connection() as conn:
                    await conn.execute(
                        change,
                        (other_org, child_id)
                        if change.startswith('UPDATE')
                        else (child_id,),
                    )
                run = await self._drive(run_id)
                go = run['steps']['go']
                self.assertEqual(
                    (go['status'], go['error'], go['port'], go['attempt']),
                    ('failed', 'child_run_not_found', 1, 1),
                )

    async def _delete_run(self, run_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.runs WHERE id = %s', (run_id,)
            )

    async def test_cancel_run_cancels_the_child(self) -> None:
        run_id = await self._start(await self._parent())
        await self._waiting(run_id)
        self.assertTrue(await self.runs.cancel(run_id))
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(self.cancels, ['go'])

    def _later(self, seconds: int) -> typing.Any:
        """Move the engine's clock ``seconds`` ahead."""
        now = engine._now
        return mock.patch.object(
            engine,
            '_now',
            lambda: now() + datetime.timedelta(seconds=seconds),
        )

    async def test_max_run_time_cancels_the_child(self) -> None:
        run_id = await self._start(
            await self._parent(settings_={'max_run_time_seconds': 600})
        )
        await self._waiting(run_id)
        with self._later(601):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'timed_out')
        self.assertEqual(self.cancels, ['go'])

    async def test_step_timeout_cancels_the_child(self) -> None:
        run_id = await self._start(
            await self._parent(timeout_seconds=600, retries=0)
        )
        await self._waiting(run_id)
        with self._later(601):
            run = await self._drive(
                run_id,
                until=lambda r: r['steps']['go']['status'] != 'running',
            )
        go = run['steps']['go']
        self.assertEqual(
            (go['status'], go['error'], go['port']), ('failed', 'timeout', 1)
        )
        self.assertEqual(self.cancels, ['go'])

    async def test_step_failure_cancels_the_child(self) -> None:
        run_id = await self._start(await self._parent(retries=0))
        # The child starts, and the step fails on the lost answer.
        self.lost = [503]
        run = await self._drive(run_id)
        go = run['steps']['go']
        self.assertEqual((go['status'], go['error']), ('failed', 'http_503'))
        self.assertEqual(len(await self._children()), 1)
        self.assertEqual(self.cancels, ['go'])


COUNT = [{'name': 'count', 'type': 'integer'}]


class ScriptStepTestCase(EngineTestCase):
    async def asyncSetUp(self) -> None:
        self.scripts = await self.enterAsyncContext(
            script_runner.open_runner(
                processes=1, max_memory=16 * 1024 * 1024, max_seconds=2.0
            )
        )
        await super().asyncSetUp()

    def _engine(self, worker_id: str) -> engine.Engine:
        runner = super()._engine(worker_id)
        runner.steps.scripts = self.scripts
        return runner

    async def test_result_branch_and_reference(self) -> None:
        # The code holds Jinja syntax: it must reach the sandbox as
        # written, while the inputs are rendered.
        echo = "f'{{{{n}}}}'\n{'count': n * 2}"
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'calc',
                    'script',
                    {
                        'inputs': {'runs': '{{ trigger.runs }}'},
                        'code': "n = len([r for r in runs if r == 'x'])\n"
                        "{'count': n, 'branch': 'many' if n > 1 else 'few'}",
                        'output_fields': COUNT,
                        'branches': ['few', 'many'],
                    },
                ),
                _node(
                    'echo',
                    'script',
                    {
                        'inputs': {'n': '{{ calc.result.count }}'},
                        'code': echo,
                        'output_fields': COUNT,
                    },
                ),
                _node(
                    'other',
                    'script',
                    {'code': "{'count': 0}", 'output_fields': COUNT},
                ),
            ],
            [
                _edge('start', 'calc'),
                _edge('calc', 'other', 0),
                _edge('calc', 'echo', 1),
            ],
        )
        run = await self._drive(
            await self._start(workflow_id, {'runs': ['x', 'y', 'x']})
        )
        self.assertEqual(run['status'], 'succeeded', run['error'])
        steps = run['steps']
        self.assertEqual(
            self._states(run),
            {
                'start': 'succeeded',
                'calc': 'succeeded',
                'echo': 'succeeded',
                'other': 'skipped',
            },
        )
        self.assertEqual(
            steps['calc']['output'],
            {'result': {'count': 2}, 'branch': 'many', 'stdout': None},
        )
        self.assertEqual(steps['calc']['port'], 1)
        self.assertEqual(steps['echo']['input']['inputs'], {'n': 2})
        self.assertEqual(steps['echo']['input']['code'], echo)
        self.assertEqual(steps['echo']['output']['result'], {'count': 4})

    async def test_script_error_fails_the_run(self) -> None:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'calc',
                    'script',
                    {
                        'code': "raise ValueError('nope')",
                        'output_fields': COUNT,
                    },
                ),
            ],
            [_edge('start', 'calc')],
            {'on_failure': 'none'},
        )
        run = await self._drive(await self._start(workflow_id))
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'script_error: ValueError: nope')
        self.assertEqual(run['steps']['calc']['attempt'], 1)


RISK = [{'name': 'risk', 'type': 'string'}]


class LLMCallStepTestCase(EngineTestCase):
    """The LLM Call step, with a fake ``POST .../prompts/run``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        #: The requests to the run endpoint.
        self.calls: list[httpx.Request] = []
        #: The answers, in order; the last one repeats. An exception
        #: is raised, as a transport failure.
        self.answers: list[httpx.Response | Exception] = []

        def run(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.api.llm_call = run

    def _answer(self, n: int = 1) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                'ref': f'workflows/{self.org}.wf.sum@{n}',
                'n': n,
                'model': 'chat',
                'model_id': 'chat-1',
                'usage': {'input_tokens': 10, 'output_tokens': 5},
                'content_sha256': 'abc',
                'text': '{"risk": "low"}',
                'result': {'risk': 'low'},
                'cost_usd': 0.001,
                'call_id': '00000000-0000-0000-0000-000000000001',
            },
        )

    @staticmethod
    def _error(status: int, code: str, retry: bool) -> httpx.Response:
        return httpx.Response(
            status, json={'detail': {'error': code, 'retry': retry}}
        )

    async def _drive_llm_call(
        self, timeout_seconds: int | None = None
    ) -> dict[str, typing.Any]:
        run_id = await self._start_llm_call(timeout_seconds)
        with (
            mock.patch.object(engine, 'RETRY_BACKOFF', 0),
            mock.patch.object(executors, 'LLM_CALL_POLL_SECONDS', 0),
        ):
            return await self._drive(run_id)

    async def _start_llm_call(
        self, timeout_seconds: int | None = None
    ) -> uuid.UUID:
        params = {
            'prompt_ref': f'workflows/{self.org}.wf.sum',
            'prompt_version': 1,
            'output_fields': RISK,
        }
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                {
                    **_node(
                        'sum',
                        'llm_call',
                        {**params, 'inputs': {'diff': '{{ trigger.diff }}'}},
                    ),
                    'timeout_seconds': timeout_seconds,
                },
                _node(
                    'then',
                    'llm_call',
                    {**params, 'inputs': {'risk': '{{ sum.result.risk }}'}},
                ),
            ],
            [_edge('start', 'sum'), _edge('sum', 'then')],
            {'on_failure': 'none'},
        )
        return await self._start(workflow_id, {'diff': 'd'})

    def _keys(self) -> list[str]:
        return [
            r.headers['Idempotency-Key'].split(':', 1)[1] for r in self.calls
        ]

    async def test_result_and_reference(self) -> None:
        self.answers = [self._answer()]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        first = self.calls[0]
        self.assertEqual(
            first.url.path, f'/organizations/{self.org}/prompts/run'
        )
        self.assertEqual(
            json.loads(first.content),
            {
                'ref': f'workflows/{self.org}.wf.sum@1',
                'variables': {'diff': 'd'},
                'output_fields': [
                    {
                        'name': 'risk',
                        'type': 'string',
                        'description': '',
                        'required': True,
                        'enum': None,
                        'format': None,
                        'items': None,
                        'fields': None,
                    }
                ],
            },
        )
        self.assertEqual(
            first.headers['Idempotency-Key'], f'{run["id"]}:sum:1'
        )
        self.assertEqual(
            first.extensions['timeout']['read'], executors.LLM_CALL_TIMEOUT
        )
        output = run['steps']['sum']['output']
        self.assertEqual(output['result'], {'risk': 'low'})
        self.assertEqual(output['prompt_version'], 1)
        self.assertEqual(output['usage']['input_tokens'], 10)
        self.assertEqual(
            run['steps']['then']['input']['inputs'], {'risk': 'low'}
        )

    async def test_retry_is_a_new_attempt(self) -> None:
        self.answers = [
            self._error(503, 'rate_limited', True),
            self._answer(),
        ]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:2'])
        self.assertEqual(run['steps']['sum']['attempt'], 2)

    async def test_call_in_progress_asks_again_with_the_same_key(
        self,
    ) -> None:
        self.answers = [
            self._error(409, 'call_in_progress', True),
            self._answer(),
        ]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_transport_failure_asks_again_with_the_same_key(
        self,
    ) -> None:
        # imbi-api may have made the call: a new key could pay twice.
        self.answers = [httpx.ReadTimeout('lost'), self._answer()]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_only_a_response_ends_the_outage(self) -> None:
        # Call 1 is refused, and the outage started an hour ago. Call 2
        # asks again. Call 3 is refused. When call 2 got no response,
        # the outage counts from call 1 and the step fails at call 3.
        # When imbi-api answered call 2, call 3 starts a new outage and
        # call 4 succeeds.
        refused = httpx.ConnectError('connection refused')
        for second, ended in (
            (TimeoutError(), False),
            (httpx.ReadTimeout('lost'), False),
            (self._error(409, 'call_in_progress', True), True),
        ):
            with self.subTest(second=second):
                self.calls.clear()
                self.answers = [refused, second, refused, self._answer()]
                run = await self._refuse_then(
                    await self._start_llm_call(), 'sum'
                )
                step = run['steps']['sum']
                if ended:
                    self.assertEqual(step['status'], 'succeeded', run)
                    self.assertEqual(len(self.calls), 5)
                else:
                    self.assertEqual(step['status'], 'failed', run)
                    self.assertEqual(step['error'], 'ConnectError')
                    self.assertEqual(len(self.calls), 3)

    async def test_error_without_a_code_asks_again_with_the_same_key(
        self,
    ) -> None:
        # A 5xx with no error code, such as a failed record of the
        # answer or a proxy page, does not tell whether the call ran.
        self.answers = [
            httpx.Response(500, text='Internal Server Error'),
            httpx.Response(502, text='<html>Bad Gateway</html>'),
            self._answer(),
        ]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:3], ['sum:1', 'sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_step_error_log_has_no_request_input(self) -> None:
        # A validation error echoes the request input; the log keeps
        # only where and what, not the value.
        detail = [
            {'input': 'secret-ticket-text', 'loc': ['body', 'x'], 'msg': 'bad'}
        ]
        self.answers = [httpx.Response(422, json={'detail': detail})]
        with self.assertLogs('imbi.workflows.engine', 'WARNING') as logs:
            await self._drive_llm_call()
        text = '\n'.join(logs.output)
        self.assertIn("'msg': 'bad'", text)
        self.assertNotIn('secret-ticket-text', text)

    async def test_token_failure_asks_again_with_the_same_key(
        self,
    ) -> None:
        # The first call can still run in imbi-api when a token refresh
        # fails during the poll. A new key could pay twice.
        self.answers = [
            self._error(409, 'call_in_progress', True),
            self._answer(),
        ]
        bearer = executors.Api.bearer
        tokens: list[int] = []

        async def failing(self_: executors.Api) -> str:
            tokens.append(1)
            if len(self.calls) == 1 and len(tokens) == 2:
                raise executors.StepError('token_http_503', retry=True)
            return await bearer(self_)

        with mock.patch.object(executors.Api, 'bearer', failing):
            run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_wait_ends_before_the_engine_cancels_the_call(
        self,
    ) -> None:
        # A cancelled call is retried with a new key while imbi-api can
        # still run the first call. The wait must end first, so that
        # the step asks again with the same key.
        self.config.lease_seconds = 60
        self.answers = [self._answer()]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertLess(self.calls[0].extensions['timeout']['read'], 30)

    async def test_wait_counts_the_time_to_get_the_org_slug(self) -> None:
        # The engine limit includes the org_slug lookup. Limit 1s,
        # budget 0.9s, lookup 0.5s: the wait must be below 0.5s.
        self.config.lease_seconds = 31
        self.answers = [self._answer()]
        org_slug = executors.Executors.org_slug

        async def slow(self_: executors.Executors, org_id: str) -> str:
            await asyncio.sleep(0.5)
            return await org_slug(self_, org_id)

        with mock.patch.object(executors.Executors, 'org_slug', slow):
            run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertLess(self.calls[0].extensions['timeout']['read'], 0.5)
        self.assertEqual(set(self._keys()), {'sum:1', 'then:1'})

    async def test_slow_org_slug_lookup_keeps_the_attempt(self) -> None:
        # After an unknown outcome the step resumes. A lookup slower
        # than the budget must not let the engine cancel the step and
        # retry it with a new key. Limit 1s, budget 0.9s.
        self.config.lease_seconds = 31
        self.answers = [
            self._error(409, 'call_in_progress', True),
            self._answer(),
        ]
        org_slug = executors.Executors.org_slug
        lookups: list[str] = []

        async def slow(self_: executors.Executors, org_id: str) -> str:
            lookups.append(org_id)
            if len(lookups) == 2:
                await asyncio.sleep(5)
            return await org_slug(self_, org_id)

        with mock.patch.object(executors.Executors, 'org_slug', slow):
            run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_failed_org_slug_lookup_keeps_the_attempt(self) -> None:
        # After an unknown outcome the step resumes. A lost graph
        # connection in the lookup must not retry with a new key.
        self.answers = [
            self._error(409, 'call_in_progress', True),
            self._answer(),
        ]
        org_slug = executors.Executors.org_slug
        lookups: list[str] = []

        async def flaky(self_: executors.Executors, org_id: str) -> str:
            lookups.append(org_id)
            if len(lookups) == 2:
                raise psycopg.OperationalError('connection lost')
            return await org_slug(self_, org_id)

        with mock.patch.object(executors.Executors, 'org_slug', flaky):
            run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_slow_response_asks_again_with_the_same_key(self) -> None:
        # The httpx timeout limits each phase, not the total. A response
        # that is slower than the budget must not let the engine cancel
        # the step and retry it with a new key. Limit 1s, budget 0.9s.
        self.config.lease_seconds = 31
        answer = self._answer()

        async def slow(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            if len(self.calls) == 1:
                await asyncio.sleep(5)
            return answer

        self.api.llm_call = slow
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'succeeded', run['error'])
        self.assertEqual(self._keys()[:2], ['sum:1', 'sum:1'])
        self.assertEqual(run['steps']['sum']['attempt'], 1)

    async def test_step_timeout_does_not_retry(self) -> None:
        # #990: the step timeout counts all attempts, so a step that used
        # it has no time for a retry. Timeout 1s: the call of attempt 1
        # is still in progress when the timeout ends.
        self.answers = [self._error(409, 'call_in_progress', True)]
        run = await self._drive_llm_call(timeout_seconds=1)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['steps']['sum']['error'], 'timeout')
        self.assertEqual(run['steps']['sum']['attempt'], 1)
        self.assertEqual(set(self._keys()), {'sum:1'})

    async def test_provider_outcome_unknown_fails(self) -> None:
        self.answers = [self._error(502, 'provider_outcome_unknown', False)]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'provider_outcome_unknown')
        self.assertEqual(len(self.calls), 1)

    async def test_error_without_retry_fails(self) -> None:
        self.answers = [self._error(422, 'model_no_structured_output', False)]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'model_no_structured_output')
        self.assertEqual(len(self.calls), 1)

    async def test_version_mismatch_fails(self) -> None:
        self.answers = [self._answer(n=2)]
        run = await self._drive_llm_call()
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'prompt_version_mismatch')
        self.assertEqual(len(self.calls), 1)


class PluginStepTestCase(EngineTestCase):
    """Plugin steps (ADR 0032), with a fake ``POST .../run``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        step_tests._load()
        self.addCleanup(registry_tests._reset_registry)
        #: The requests to the run endpoint.
        self.calls: list[httpx.Request] = []
        #: The answers, in order; the last one repeats.
        self.answers: list[httpx.Response] = []
        #: Seconds each answer takes.
        self.delay = 0.0

        async def run(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            await asyncio.sleep(self.delay)
            return self.answers[min(len(self.calls), len(self.answers)) - 1]

        self.api.plugin_step = run

    @staticmethod
    def _result(**result: typing.Any) -> httpx.Response:
        return httpx.Response(
            200,
            json={'output': None, 'port': '', 'poll': False, 'state': {}}
            | result,
        )

    async def _gate(
        self, timeout_seconds: int | None = None, retries: int | None = None
    ) -> uuid.UUID:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                {
                    **_node(
                        'gate',
                        'stepper.metric_threshold',
                        {
                            'integration': 'grafana-prod',
                            'project_id': 'proj-1',
                            'query': 'up',
                            'below': 2,
                        },
                    ),
                    'timeout_seconds': timeout_seconds,
                    'retries': retries,
                },
                _node('passed', 'wait', {'duration': '1s'}),
                _node('failed', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'gate'),
                _edge('gate', 'passed', 0),
                _edge('gate', 'failed', 1),
            ],
        )
        return await self._start(workflow_id)

    async def test_action(self) -> None:
        self.answers = [self._result(output={'value': 2.5})]
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'gather',
                    'stepper.gather_metrics',
                    {
                        'integration': 'grafana-prod',
                        'datasource': 'prom',
                        'query': '{{ trigger.query }}',
                    },
                ),
            ],
            [_edge('start', 'gather')],
        )
        run_id = await self._start(workflow_id, {'query': 'up'})
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['gather']['output'], {'value': 2.5})
        request = self.calls[0]
        self.assertEqual(
            request.url.path,
            f'/organizations/{self.org}/integrations/grafana-prod'
            '/workflow-steps/stepper.gather_metrics/run',
        )
        self.assertEqual(
            request.headers['Idempotency-Key'], f'{run_id}:gather:1:0'
        )
        body = json.loads(request.content)
        self.assertEqual(body['params'], {'datasource': 'prom', 'query': 'up'})
        self.assertIsNone(body['project_id'])
        self.assertEqual(
            body['call']['idempotency_key'], f'{run_id}:gather:1:0'
        )
        # 90% of the 300 second step limit; imbi-api applies its own.
        self.assertLessEqual(body['time_limit_seconds'], 270)

    async def test_gate_takes_the_named_port(self) -> None:
        self.answers = [self._result(output={'value': 3}, port='Failed')]
        run = await self._drive(await self._gate())
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['gate']['port'], 1)
        self.assertEqual(run['steps']['failed']['status'], 'succeeded')
        self.assertEqual(run['steps']['passed']['status'], 'skipped')
        body = json.loads(self.calls[0].content)
        self.assertEqual(body['project_id'], 'proj-1')

    async def test_unknown_port_fails(self) -> None:
        self.answers = [self._result(output={'value': 3}, port='Maybe')]
        run = await self._drive(await self._gate())
        self.assertEqual(
            run['steps']['gate']['error'], 'plugin_result_invalid'
        )
        self.assertEqual(run['steps']['gate']['port'], 1)

    async def test_poll_until_a_port(self) -> None:
        self.answers = [
            self._result(poll=True, state={'n': 1}),
            self._result(output={'value': 1}, port='Pass'),
        ]
        run_id = await self._gate()
        await self._drive(run_id, lambda r: len(self.calls) == 1)
        run = await self._run(run_id)
        self.assertEqual(run['steps']['gate']['status'], 'running')
        self.assertEqual(
            run['steps']['gate']['state'],
            {'poll': 1, 'poll_state': {'n': 1}},
        )
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT due_at - NOW() FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
            assert row is not None
            # poll_seconds of the fixture step.
            self.assertGreater(row[0], datetime.timedelta(seconds=50))
            await conn.execute(
                'UPDATE workflow_runtime.runs SET due_at = NOW()'
                ' WHERE id = %s',
                (run_id,),
            )
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['gate']['port'], 0)
        self.assertEqual(
            self.calls[1].headers['Idempotency-Key'], f'{run_id}:gate:1:1'
        )
        self.assertEqual(
            json.loads(self.calls[1].content)['call']['state'], {'n': 1}
        )

    async def test_timeout_takes_the_failed_port(self) -> None:
        self.delay = 5
        self.answers = [self._result(output={'value': 1}, port='Pass')]
        run = await self._drive(await self._gate(timeout_seconds=1))
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['gate']['status'], 'failed')
        self.assertEqual(run['steps']['gate']['error'], 'timeout')
        self.assertEqual(run['steps']['gate']['port'], 1)
        self.assertEqual(run['steps']['failed']['status'], 'succeeded')

    async def test_server_error_is_retried(self) -> None:
        self.answers = [
            httpx.Response(
                502, json={'detail': {'error': 'plugin_error', 'retry': True}}
            ),
            self._result(output={'value': 1}, port='Pass'),
        ]
        run_id = await self._gate(retries=1)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['gate']['attempt'], 2)
        self.assertEqual(run['steps']['gate']['port'], 0)
        self.assertEqual(
            [c.headers['Idempotency-Key'] for c in self.calls],
            [f'{run_id}:gate:1:0', f'{run_id}:gate:2:0'],
        )

    async def test_retry_does_not_reset_the_step_timeout(self) -> None:
        # #990: the step timeout counts the calls of all attempts. Mark
        # attempt 1 as 295s of 300s, so attempt 2 has 5s. Its call does
        # not answer, so only the step timeout can end it.
        self.answers = [
            httpx.Response(
                502, json={'detail': {'error': 'plugin_error', 'retry': True}}
            ),
            self._result(output={'value': 1}, port='Pass'),
        ]
        run_id = await self._gate(timeout_seconds=300, retries=3)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 3600):
            await self._drive(
                run_id,
                lambda r: r['steps'].get('gate', {}).get('attempt') == 2,
            )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET started_at = NOW(),'
                " used_seconds = 295 WHERE run_id = %s AND node_id = 'gate'",
                (run_id,),
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET due_at = NOW()'
                ' WHERE id = %s',
                (run_id,),
            )
        self.delay = 60
        run = await self._drive(run_id)
        self.assertEqual(run['steps']['gate']['error'], 'timeout', run)
        self.assertEqual(run['steps']['gate']['port'], 1)
        self.assertEqual(run['steps']['gate']['attempt'], 2)
        self.assertEqual(len(self.calls), 2)
        body = json.loads(self.calls[1].content)
        self.assertLessEqual(body['time_limit_seconds'], 5)

    async def test_error_after_the_step_timeout_does_not_retry(self) -> None:
        # #990: a retryable error that comes when the step timeout has
        # ended fails the step. The clock moves 400s past the 300s
        # timeout before the call answers.
        now = engine._now
        late = mock.patch.object(
            engine, '_now', lambda: now() + datetime.timedelta(seconds=400)
        )
        self.addCleanup(late.stop)

        async def answer(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            late.start()
            return httpx.Response(
                502, json={'detail': {'error': 'plugin_error', 'retry': True}}
            )

        self.api.plugin_step = answer
        run_id = await self._gate(timeout_seconds=300, retries=3)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 3600):
            run = await self._drive(
                run_id,
                lambda r: r['steps'].get('gate', {}).get('status') == 'failed'
                or r['steps'].get('gate', {}).get('attempt') == 2,
            )
        late.stop()
        self.assertEqual(run['steps']['gate']['status'], 'failed', run)
        self.assertEqual(run['steps']['gate']['attempt'], 1)
        self.assertEqual(len(self.calls), 1)

    async def test_slow_marker_write_fails_before_the_call(self) -> None:
        # #990: the write of call_started_at can use the rest of the
        # step timeout. Then the step fails and does not make the call.
        now = engine._now
        late = mock.patch.object(
            engine, '_now', lambda: now() + datetime.timedelta(seconds=400)
        )
        self.addCleanup(late.stop)
        update = store.update

        async def slow_update(*args: typing.Any, **kwargs: typing.Any) -> None:
            await update(*args, **kwargs)
            if kwargs.get('call_started_at') is not None:
                late.start()

        run_id = await self._gate(timeout_seconds=300, retries=3)
        with (
            mock.patch.object(store, 'update', slow_update),
            mock.patch.object(engine, 'RETRY_BACKOFF', 3600),
        ):
            run = await self._drive(
                run_id,
                lambda r: r['steps'].get('gate', {}).get('status') == 'failed',
            )
        late.stop()
        self.assertEqual(run['steps']['gate']['error'], 'timeout', run)
        self.assertEqual(run['steps']['gate']['attempt'], 1)
        self.assertEqual(self.calls, [])

    async def test_client_error_fails(self) -> None:
        self.answers = [httpx.Response(404, json={'detail': 'not found'})]
        run = await self._drive(await self._gate())
        self.assertEqual(run['steps']['gate']['error'], 'http_404')
        self.assertEqual(len(self.calls), 1)

    async def test_call_in_progress_asks_again_with_the_key(self) -> None:
        self.answers = [
            httpx.Response(
                409,
                json={'detail': {'error': 'call_in_progress', 'retry': True}},
            ),
        ]
        run_id = await self._gate()
        await self._drive(run_id, lambda r: len(self.calls) == 1)
        run = await self._run(run_id)
        self.assertEqual(run['steps']['gate']['status'], 'running')
        self.assertEqual(run['steps']['gate']['attempt'], 1)
        self.assertEqual(run['steps']['gate']['state'], {})

    async def test_removed_plugin_fails_the_run(self) -> None:
        run_id = await self._gate()
        registry_tests._reset_registry()
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'unknown_type:stepper.metric_threshold')
        self.assertEqual(self.calls, [])
        self.assertEqual(
            [e.rsplit('/', 1)[1] for e in self.api.emails], ['failure-notice']
        )

    def _acts(self) -> None:
        """Make the plugin steps act and not be safe to repeat."""
        get = registry.get

        def patched(name: str) -> step_type.StepType | None:
            found = get(name)
            if found is not None and found.plugin:
                return dataclasses.replace(
                    found, side_effect=True, idempotent=False
                )
            return found

        patcher = mock.patch.object(registry, 'get', patched)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _keys(self) -> list[str]:
        return [c.headers['Idempotency-Key'] for c in self.calls]

    _PLUGIN_TIMEOUT = httpx.Response(
        504, json={'detail': {'error': 'plugin_timeout', 'retry': True}}
    )
    _PROXY_502 = httpx.Response(502, text='<html>Bad Gateway</html>')

    async def test_plugin_timeout_retry_uses_a_new_key(self) -> None:
        self.answers = [
            self._PLUGIN_TIMEOUT,
            self._result(output={'value': 1}, port='Pass'),
        ]
        run_id = await self._gate(retries=1)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._drive(run_id)
        self.assertEqual(run['steps']['gate']['port'], 0, run)
        self.assertEqual(
            self._keys(), [f'{run_id}:gate:1:0', f'{run_id}:gate:2:0']
        )

    async def test_plugin_timeout_fails_a_step_that_acts(self) -> None:
        self._acts()
        self.answers = [self._PLUGIN_TIMEOUT]
        run = await self._drive(await self._gate(retries=1))
        self.assertEqual(run['steps']['gate']['error'], 'plugin_timeout')
        self.assertEqual(run['steps']['gate']['port'], 1)
        self.assertEqual(len(self.calls), 1)

    async def test_proxy_502_retry_sends_the_key_again(self) -> None:
        self._acts()
        self.answers = [
            self._PROXY_502,
            self._result(output={'value': 1}, port='Pass'),
        ]
        run_id = await self._gate(retries=1)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            await self._drive(run_id, lambda r: len(self.calls) == 1)
            run = await self._run(run_id)
            self.assertEqual(run['steps']['gate']['attempt'], 2)
            self.assertEqual(run['steps']['gate']['state'], {'key_attempt': 1})
            run = await self._drive(run_id)
        self.assertEqual(run['steps']['gate']['port'], 0, run)
        self.assertEqual(
            self._keys(), [f'{run_id}:gate:1:0', f'{run_id}:gate:1:0']
        )

    async def test_token_failure_keeps_the_key(self) -> None:
        self._acts()
        api = self.engine.steps.api

        async def run(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            if len(self.calls) == 1:
                # The token lapses, and its refresh fails once.
                api._token = None
                self.api.token_errors = 1
                return self._PROXY_502
            return self._result(output={'value': 1}, port='Pass')

        self.api.plugin_step = run
        run_id = await self._gate(retries=2)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run_ = await self._drive(run_id)
        self.assertEqual(run_['steps']['gate']['port'], 0, run_)
        self.assertEqual(run_['steps']['gate']['attempt'], 3)
        self.assertEqual(
            self._keys(), [f'{run_id}:gate:1:0', f'{run_id}:gate:1:0']
        )

    async def test_restart_sends_the_key_again(self) -> None:
        self._acts()
        self.answers = [self._result(output={'value': 1}, port='Pass')]
        real = self.engine.steps.run

        async def crashing(call: executors.Call) -> executors.Outcome:
            await real(call)
            raise Crash

        self.engine.steps.run = crashing  # type: ignore[method-assign]
        run_id = await self._gate()
        with self.assertRaises(Crash):
            await self._drive(run_id)
        self.engine.steps.run = real  # type: ignore[method-assign]
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.leases'
                " SET expires_at = NOW() - INTERVAL '1 second'"
                ' WHERE run_id = %s',
                (run_id,),
            )
        run = await self._drive(run_id)
        self.assertEqual(run['steps']['gate']['port'], 0, run)
        self.assertIsNone(run['steps']['gate']['error'])
        self.assertEqual(
            self._keys(), [f'{run_id}:gate:1:0', f'{run_id}:gate:1:0']
        )

    async def test_poll_wakes_at_the_step_timeout(self) -> None:
        self.answers = [self._result(poll=True)]
        run_id = await self._gate(timeout_seconds=10)
        await self._drive(run_id, lambda r: len(self.calls) == 1)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT due_at - NOW() FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        # Not after poll_seconds (60) of the fixture step.
        self.assertLess(row[0], datetime.timedelta(seconds=11))


class HttpStepTestCase(EngineTestCase):
    """HTTP request steps, with a fake imbi-api ``POST .../http``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        #: The requests to the route.
        self.calls: list[httpx.Request] = []
        #: The answers, in order; the last one repeats. An exception
        #: is raised, as a transport failure.
        self.answers: list[httpx.Response | Exception] = []

        async def send(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.api.http_step = send

    @staticmethod
    def _response(status: int = 200, **output: typing.Any) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                'status': status,
                'headers': {'content-type': 'application/json'},
                'json': None,
                'text': None,
            }
            | output,
        )

    @staticmethod
    def _error(status: int, code: str, *, retry: bool) -> httpx.Response:
        return httpx.Response(
            status, json={'detail': {'error': code, 'retry': retry}}
        )

    async def _fetch(
        self, retries: int | None = None, **params: typing.Any
    ) -> uuid.UUID:
        workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                {
                    **_node(
                        'fetch',
                        'http',
                        {
                            'url': 'https://api.example.com/pulls/'
                            '{{ trigger.number }}',
                            'headers': {'Accept': 'application/json'},
                            'secrets': {
                                'github': {
                                    'reference': 'secret://prod/github',
                                    'purpose': 'github_read',
                                }
                            },
                            'auth': 'github',
                        }
                        | params,
                    ),
                    'retries': retries,
                },
                _node('passed', 'wait', {'duration': '1s'}),
                _node('failed', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'fetch'),
                _edge('fetch', 'passed', 0),
                _edge('fetch', 'failed', 1),
            ],
        )
        return await self._start(workflow_id, {'number': 7})

    async def test_success_takes_succeeded(self) -> None:
        self.answers = [self._response(json={'body': 'verbatim'})]
        run_id = await self._fetch()
        run = await self._drive(run_id)
        self.assertEqual(run['status'], 'succeeded', run)
        step = run['steps']['fetch']
        self.assertEqual(step['port'], 0)
        self.assertEqual(step['output']['json'], {'body': 'verbatim'})
        self.assertIsNone(step['output']['result'])
        self.assertEqual(run['steps']['failed']['status'], 'skipped')
        request = self.calls[0]
        self.assertEqual(
            request.url.path,
            f'/organizations/{self.org}/workflows/{self.slug}/runs/{run_id}'
            '/steps/fetch/http',
        )
        self.assertEqual(
            request.headers['Idempotency-Key'], f'{run_id}:fetch:1'
        )
        body = json.loads(request.content)
        self.assertLessEqual(body.pop('time_limit_seconds'), 54)
        self.assertEqual(
            body,
            {
                'attempt': 1,
                'method': 'GET',
                'url': 'https://api.example.com/pulls/7',
                'headers': {'Accept': 'application/json'},
                'query': {},
                'body': None,
                'project_id': None,
            },
        )

    async def test_other_status_takes_failed(self) -> None:
        self.answers = [self._response(404, json={'message': 'Not Found'})]
        run = await self._drive(await self._fetch())
        step = run['steps']['fetch']
        self.assertEqual((step['status'], step['port']), ('failed', 1))
        self.assertEqual(step['output']['status'], 404)
        self.assertEqual(run['steps']['failed']['status'], 'succeeded')
        self.assertEqual(run['steps']['passed']['status'], 'skipped')

    async def test_budget_counts_the_time_to_get_the_org_slug(self) -> None:
        # Limit 1s, budget 0.9s, lookup 0.5s: imbi-api gets less than
        # 0.4s and the wait ends before the engine cancels the call.
        self.config.lease_seconds = 31
        self.answers = [self._response()]
        org_slug = executors.Executors.org_slug

        async def slow(self_: executors.Executors, org_id: str) -> str:
            await asyncio.sleep(0.5)
            return await org_slug(self_, org_id)

        with mock.patch.object(executors.Executors, 'org_slug', slow):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['status'], 'succeeded', run)
        body = json.loads(self.calls[0].content)
        self.assertLess(body['time_limit_seconds'], 0.4)
        self.assertLess(self.calls[0].extensions['timeout']['read'], 0.5)

    async def test_budget_counts_the_time_to_get_the_token(self) -> None:
        self.config.lease_seconds = 31
        self.answers = [self._response()]
        bearer = executors.Api.bearer
        waits: list[bool] = []

        async def slow(self_: executors.Api) -> str:
            if not waits:
                waits.append(True)
                await asyncio.sleep(0.5)
            return await bearer(self_)

        with mock.patch.object(executors.Api, 'bearer', slow):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['status'], 'succeeded', run)
        body = json.loads(self.calls[0].content)
        self.assertLess(body['time_limit_seconds'], 0.4)
        self.assertLess(self.calls[0].extensions['timeout']['read'], 0.5)

    async def test_refused_token_retries_on_the_longer_backoff(self) -> None:
        # The token request is refused, as while imbi-api restarts: the
        # step waits UNREACHABLE_BACKOFF, not RETRY_BACKOFF.
        self.answers = [self._response()]
        api = self.engine.steps.api
        step_path = executors.Executors._step_path
        lapsed: list[bool] = []

        async def lapse(self_: executors.Executors, *args: typing.Any) -> str:
            path = await step_path(self_, *args)
            if not lapsed:
                lapsed.append(True)
                api._token = None
                self.api.refused = 1
            return path

        with (
            mock.patch.object(executors.Executors, '_step_path', lapse),
            mock.patch.object(engine, 'RETRY_BACKOFF', 3600),
            mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0),
        ):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(run['steps']['fetch']['attempt'], 1)
        self.assertEqual(len(self.calls), 1)

    async def test_yield_without_api_keeps_the_outage_start(self) -> None:
        # Call 1 is refused. Call 2 yields before it calls imbi-api, so
        # the outage did not end. Call 3 is refused: the outage counts
        # from call 1, which is longer than the limit, so the step fails.
        # If call 2 ended the outage, call 3 would wait and call 4 would
        # succeed.
        self.answers = [self._response()]
        api = self.engine.steps.api
        step_path = executors.Executors._step_path
        paths: list[bool] = []

        async def lapse(self_: executors.Executors, *args: typing.Any) -> str:
            paths.append(True)
            if len(paths) == 2:
                raise TimeoutError
            path = await step_path(self_, *args)
            if len(paths) <= 3:
                api._token = None
                self.api.refused = 1
            return path

        run_id = await self._fetch()
        with mock.patch.object(executors.Executors, '_step_path', lapse):
            await self._drive(
                run_id,
                until=lambda r: (
                    r['steps'].get('fetch', {}).get('error') == 'ConnectError'
                ),
            )
            # The outage started an hour ago; call 2 is due now.
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE workflow_runtime.step_runs SET state = state'
                    " || jsonb_build_object('unreachable_since',"
                    " NOW() - INTERVAL '1 hour'),"
                    " started_at = NOW() - INTERVAL '1 second'"
                    " WHERE run_id = %s AND node_id = 'fetch'",
                    (run_id,),
                )
                await conn.execute(
                    'UPDATE workflow_runtime.runs SET due_at = NOW()'
                    ' WHERE id = %s',
                    (run_id,),
                )
            with mock.patch.object(engine, 'UNREACHABLE_BACKOFF', 0):
                run = await self._drive(run_id)
        self.assertEqual(len(paths), 3)
        self.assertEqual(run['steps']['fetch']['error'], 'ConnectError')
        self.assertEqual(run['steps']['fetch']['status'], 'failed')
        self.assertEqual(self.calls, [])

    async def test_error_without_a_response_keeps_the_outage_start(
        self,
    ) -> None:
        # Call 1 is refused, and the outage started an hour ago. Call 2
        # gets no response (an unknown error, retried). Call 3 is
        # refused: the outage counts from call 1, so the step fails.
        refused = httpx.ConnectError('connection refused')
        self.answers = [
            refused,
            httpx.ReadTimeout('no response'),
            refused,
            self._response(),
        ]
        run = await self._refuse_then(await self._fetch(), 'fetch')
        step = run['steps']['fetch']
        self.assertEqual(step['status'], 'failed', run)
        self.assertEqual(step['error'], 'ConnectError')
        self.assertEqual(step['attempt'], 2)
        self.assertEqual(len(self.calls), 3)

    async def test_error_response_ends_the_outage(self) -> None:
        # Call 1 is refused, and the outage started an hour ago. Call 2
        # gets a 502 from imbi-api, so that outage ended. Call 3 is
        # refused: a new outage starts at call 3, so the step waits and
        # call 4 succeeds.
        refused = httpx.ConnectError('connection refused')
        self.answers = [
            refused,
            httpx.Response(502),
            refused,
            self._response(),
        ]
        run = await self._refuse_then(await self._fetch(), 'fetch')
        step = run['steps']['fetch']
        self.assertEqual(step['status'], 'succeeded', run)
        self.assertEqual(step['attempt'], 2)
        self.assertEqual(len(self.calls), 4)

    async def test_outage_end_is_kept_for_another_worker(self) -> None:
        # Call 1 is refused, and the outage started an hour ago. Call 2
        # gets a new token from imbi-api, then no response. Call 3 runs
        # on a worker that did not see that token response, and is
        # refused: the state records the end of the first outage, so a
        # new outage starts, the step waits, and call 4 succeeds.
        refused = httpx.ConnectError('connection refused')
        self.answers = [
            refused,
            httpx.ReadTimeout('no response'),
            refused,
            self._response(),
        ]
        send = self.api.http_step

        async def other_worker(request: httpx.Request) -> httpx.Response:
            if len(self.calls) == 2:
                self.engine.steps.api.answered_at = None
            return await send(request)

        self.api.http_step = other_worker
        run = await self._refuse_then(
            await self._fetch(), 'fetch', refresh=True
        )
        step = run['steps']['fetch']
        self.assertEqual(step['status'], 'succeeded', run)
        self.assertEqual(len(self.calls), 4)

    async def test_token_refresh_ends_the_outage(self) -> None:
        # Call 1 is refused, and the outage started an hour ago. Call 2
        # gets a new token from imbi-api, so that outage ended, and then
        # is refused: a new outage starts, so the step waits and call 3
        # succeeds.
        refused = httpx.ConnectError('connection refused')
        self.answers = [refused, refused, self._response()]
        run_id = await self._fetch()
        run = await self._refuse_then(run_id, 'fetch', refresh=True)
        step = run['steps']['fetch']
        self.assertEqual(step['status'], 'succeeded', run)
        self.assertEqual(step['attempt'], 1)
        self.assertEqual(len(self.calls), 3)
        # One retry event for each of the two outages.
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT COUNT(*) FROM workflow_runtime.run_events'
                " WHERE run_id = %s AND payload ? 'retry_of'",
                (run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        self.assertEqual(row[0], 2)

    async def test_wait_ends_by_the_limit_when_every_token_is_slow(
        self,
    ) -> None:
        self.config.lease_seconds = 31
        loop = asyncio.get_running_loop()
        started: list[float] = []
        sent: list[float] = []
        send = self.api.http_step
        assert send is not None

        async def timed(request: httpx.Request) -> httpx.Response:
            sent.append(loop.time())
            return await send(request)

        self.api.http_step = timed
        self.answers = [self._response()]
        bearer = executors.Api.bearer
        http_step = executors.Executors._http

        async def slow(self_: executors.Api) -> str:
            await asyncio.sleep(0.3 if started else 0)
            return await bearer(self_)

        async def start(
            self_: executors.Executors, call: executors.Call
        ) -> executors.Outcome:
            started.append(loop.time())
            return await http_step(self_, call)

        with (
            mock.patch.object(executors.Api, 'bearer', slow),
            mock.patch.object(executors.Executors, '_http', start),
        ):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['status'], 'succeeded', run)
        read = self.calls[0].extensions['timeout']['read']
        self.assertLessEqual(sent[0] + read, started[0] + 1.05)

    async def test_slow_org_slug_lookup_sends_nothing(self) -> None:
        # A lookup slower than the budget resumes the step with the
        # same attempt instead of sending with no time left.
        self.config.lease_seconds = 31
        self.answers = [self._response()]
        org_slug = executors.Executors.org_slug
        lookups: list[str] = []

        async def slow(self_: executors.Executors, org_id: str) -> str:
            lookups.append(org_id)
            if len(lookups) == 1:
                await asyncio.sleep(5)
            return await org_slug(self_, org_id)

        with mock.patch.object(executors.Executors, 'org_slug', slow):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['status'], 'succeeded', run)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(run['steps']['fetch']['attempt'], 1)

    async def test_output_fields(self) -> None:
        fields = [
            {'name': 'body', 'type': 'string', 'required': True},
            {
                'name': 'user',
                'type': 'object',
                'fields': [{'name': 'login', 'type': 'string'}],
            },
        ]
        self.answers = [
            self._response(
                json={'body': 'text', 'id': 1, 'user': {'login': 'a', 'id': 2}}
            )
        ]
        run = await self._drive(await self._fetch(output_fields=fields))
        self.assertEqual(
            run['steps']['fetch']['output']['result'],
            {'body': 'text', 'user': {'login': 'a'}},
        )
        self.answers = [self._response(json={'id': 1})]
        run = await self._drive(await self._fetch(output_fields=fields))
        self.assertEqual(run['steps']['fetch']['error'], 'http_result_invalid')

    async def test_get_retries_a_transport_error(self) -> None:
        self.answers = [
            self._error(502, 'http_transport_error', retry=True),
            self._response(json={}),
        ]
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['steps']['fetch']['port'], 0, run)
        self.assertEqual(
            [
                r.headers['Idempotency-Key'].rsplit(':', 1)[1]
                for r in self.calls
            ],
            ['1', '2'],
        )

    def _keys(self) -> list[str]:
        return [
            r.headers['Idempotency-Key'].rsplit(':', 1)[1] for r in self.calls
        ]

    async def _run_with(
        self, *answers: httpx.Response, **params: typing.Any
    ) -> dict[str, typing.Any]:
        self.calls.clear()
        self.answers = list(answers)
        with mock.patch.object(engine, 'RETRY_BACKOFF', 0):
            return await self._drive(await self._fetch(**params))

    async def test_maybe_sent_is_retried_only_for_safe_methods(self) -> None:
        for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'):
            for status, code in (
                (504, 'http_timeout'),
                (502, 'http_transport_error'),
            ):
                with self.subTest(method=method, code=code):
                    run = await self._run_with(
                        self._error(status, code, retry=True),
                        self._response(json={}),
                        method=method,
                    )
                    step = run['steps']['fetch']
                    if method == 'HEAD':
                        self.assertEqual(step['port'], 0, run)
                        self.assertEqual(self._keys(), ['1', '2'])
                    else:
                        self.assertEqual(step['error'], code, run)
                        self.assertEqual(len(self.calls), 1)

    async def test_retries_let_a_post_retry(self) -> None:
        run = await self._run_with(
            self._error(502, 'http_transport_error', retry=True),
            self._response(json={}),
            retries=1,
            method='POST',
            body={'a': 1},
        )
        self.assertEqual(run['steps']['fetch']['port'], 0, run)
        self.assertEqual(self._keys(), ['1', '2'])

    async def test_get_retries_a_timeout(self) -> None:
        run = await self._run_with(
            self._error(504, 'http_timeout', retry=True),
            self._response(json={}),
        )
        self.assertEqual(run['steps']['fetch']['port'], 0, run)
        self.assertEqual(self._keys(), ['1', '2'])

    async def test_refusal_is_not_retried(self) -> None:
        run = await self._run_with(
            self._error(422, 'no_grant', retry=False),
            self._response(json={}),
        )
        step = run['steps']['fetch']
        self.assertEqual((step['error'], step['port']), ('no_grant', 1))
        self.assertEqual(run['steps']['passed']['status'], 'skipped')
        self.assertEqual(len(self.calls), 1)

    async def test_unknown_outcome_is_not_retried(self) -> None:
        run = await self._run_with(
            self._error(409, 'outcome_unknown', retry=False),
            self._response(json={}),
        )
        self.assertEqual(run['steps']['fetch']['error'], 'outcome_unknown')
        self.assertEqual(len(self.calls), 1)

    async def test_lost_response_sends_the_key_again(self) -> None:
        run = await self._run_with(
            httpx.Response(502, text='<html>Bad gateway</html>'),
            self._response(json={}),
            method='POST',
        )
        self.assertEqual(run['steps']['fetch']['port'], 0, run)
        self.assertEqual(self._keys(), ['1', '1'])
        self.assertEqual(
            [json.loads(r.content)['attempt'] for r in self.calls], [1, 2]
        )

    async def test_call_in_progress_resumes(self) -> None:
        self.answers = [
            self._error(409, 'call_in_progress', retry=True),
            self._response(json={}),
        ]
        with mock.patch.object(executors, 'HTTP_CALL_POLL_SECONDS', 0):
            run = await self._drive(await self._fetch())
        self.assertEqual(run['steps']['fetch']['port'], 0, run)
        self.assertEqual(
            [r.headers['Idempotency-Key'] for r in self.calls],
            [self.calls[0].headers['Idempotency-Key']] * 2,
        )


class HttpActivatorTestCase(EngineTestCase):
    """The activator of an HTTP request step with secrets must be able
    to grant them, by the rule of activation (:func:`http.may_grant`)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.role = f'role-{uuid.uuid4().hex[:10]}'
        await self.graph.execute(
            """
            MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->(:Organization)
            SET u.is_admin = false, m.role = {role}
            CREATE (:Role {{slug: {role}}})
            RETURN 1 AS ok
            """,
            {'email': self.email, 'role': self.role},
            ['ok'],
        )
        self.addAsyncCleanup(self._delete_role)
        await secret_broker.initialize()
        self.secrets = secret_broker.store.SecretStore(self.pool)
        self.addAsyncCleanup(
            secret_support.delete_secrets, self.pool, self.org
        )
        self.workflow_id = await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'fetch',
                    'http',
                    {
                        'url': 'https://api.example.com/',
                        'secrets': {
                            'github': {
                                'reference': 'secret://prod/github#token',
                                'purpose': 'github_read',
                            }
                        },
                        'auth': 'github',
                    },
                ),
            ],
            [_edge('start', 'fetch')],
        )

    async def _delete_role(self) -> None:
        await self.graph.execute(
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': self.role},
            ['ok'],
        )

    async def _hold(self, *names: str) -> None:
        for name in names:
            await self.graph.execute(
                """
                MATCH (r:Role {{slug: {role}}})
                MERGE (p:Permission {{name: {name}}})
                CREATE (r)-[:GRANTS]->(p)
                RETURN 1 AS ok
                """,
                {'role': self.role, 'name': name},
                ['ok'],
            )

    async def _binding(self, *, grantable: bool, org: str = '') -> None:
        org = org or self.org
        await secret_support.add_http_binding(
            self.secrets, org, 'secret://prod/github', grantable=grantable
        )
        if org != self.org:
            self.addAsyncCleanup(secret_support.delete_secrets, self.pool, org)

    async def _leave_team(self) -> None:
        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )

    async def _started(self) -> dict[str, typing.Any]:
        return await self._drive(
            await self._start(self.workflow_id),
            until=lambda r: r['status'] == 'failed' or bool(r['steps']),
        )

    async def _assert_starts(self) -> None:
        run = await self._started()
        self.assertIsNone(run['error'], run)
        self.assertIn('fetch', run['steps'])

    async def _assert_refused(self) -> None:
        run = await self._started()
        self.assertEqual(run['error'], 'activator_lacks_permission')

    async def test_binding_that_is_not_grantable(self) -> None:
        await self._hold('secret_grant:write')
        await self._binding(grantable=False)
        await self._assert_refused()

    async def test_grantable_binding_and_owner_team_member(self) -> None:
        await self._hold('secret_grant:write')
        await self._binding(grantable=True)
        await self._assert_starts()

    async def test_binding_of_another_org_does_not_count(self) -> None:
        await self._hold('secret_grant:write')
        await self._binding(grantable=True, org=f'other-{self.org}')
        await self._assert_refused()

    async def test_activator_left_the_owner_team(self) -> None:
        await self._hold('secret_grant:write')
        await self._binding(grantable=True)
        await self._leave_team()
        await self._assert_refused()

    async def test_binding_writer(self) -> None:
        await self._hold('secret_grant:write', 'secret_binding:write')
        await self._binding(grantable=False)
        await self._leave_team()
        await self._assert_starts()

    async def test_needs_secret_grant_write(self) -> None:
        await self._hold('secret_binding:write')
        await self._binding(grantable=True)
        await self._assert_refused()

    async def test_wildcard_is_not_a_permission(self) -> None:
        await self._hold('*', 'secret_grant:*', 'secret_binding:*')
        await self._binding(grantable=False)
        await self._assert_refused()

    async def test_admin(self) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) SET u.is_admin = true'
            ' RETURN 1 AS ok',
            {'email': self.email},
            ['ok'],
        )
        await self._leave_team()
        await self._assert_starts()


class AppTestCase(unittest.IsolatedAsyncioTestCase):
    def test_sentry_is_initialised_first(self) -> None:
        with mock.patch.object(app.lifespan, 'Lifespan') as composed:
            app.create_app()
        self.assertIs(sentry.sentry_lifespan, composed.call_args.args[0])

    async def test_status(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.create_app()),
            base_url='http://test',
        ) as client:
            response = await client.get('/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['service'], 'imbi-workflows')

    async def test_engine_lifespan_starts_and_stops(self) -> None:
        real_store = store.Store
        with (
            mock.patch.object(app.plugin_registry, 'load_plugins') as load,
            mock.patch.dict(
                'os.environ', {'IMBI_WORKFLOWS_POLL_INTERVAL': '0.1'}
            ),
            # An organization with no runs: this engine must not take
            # runs from other tests that share the database.
            mock.patch.object(
                store,
                'Store',
                lambda pool, worker_id: real_store(
                    pool, worker_id, f'none-{uuid.uuid4().hex}'
                ),
            ),
        ):
            async with app.engine_lifespan() as runner:
                await asyncio.sleep(0.3)
                self.assertIsInstance(runner, engine.Engine)
        load.assert_called_once_with()


class ApiErrorTestCase(unittest.IsolatedAsyncioTestCase):
    async def _error(self, response: httpx.Response) -> executors.StepError:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith('/auth/token'):
                return httpx.Response(
                    200, json={'access_token': 'token', 'expires_in': 900}
                )
            return response

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(answer)
        ) as client:
            api = executors.Api(
                client,
                settings.Workflows(
                    sa_client_id='client',
                    sa_client_secret='secret',
                    api_url='http://api',
                ),
            )
            with self.assertRaises(executors.StepError) as raised:
                await api.request('POST', '/deployments')
        return raised.exception

    async def test_token_error_is_a_response(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(503, text='unavailable')
            )
        ) as client:
            api = executors.Api(
                client,
                settings.Workflows(
                    sa_client_id='client',
                    sa_client_secret='secret',
                    api_url='http://api',
                ),
            )
            with self.assertRaises(executors.StepError) as raised:
                await api.bearer()
        self.assertEqual(raised.exception.code, 'token_http_503')
        self.assertTrue(raised.exception.responded)

    async def test_text_detail(self) -> None:
        error = await self._error(
            httpx.Response(409, json={'detail': 'Release 1.4.0 is blocked'})
        )
        self.assertEqual(error.code, 'http_409')
        self.assertFalse(error.retry)
        self.assertEqual(error.detail, 'Release 1.4.0 is blocked')

    async def test_forbidden_keeps_its_detail(self) -> None:
        detail = {'error': 'autonomous_not_allowed', 'message': 'No.'}
        error = await self._error(httpx.Response(403, json={'detail': detail}))
        self.assertEqual(error.code, 'forbidden')
        self.assertFalse(error.retry)
        self.assertEqual(error.detail, detail)

    async def test_error_code_keeps_its_detail(self) -> None:
        detail = {'error': 'slack_unreachable', 'retry': True}
        error = await self._error(httpx.Response(502, json={'detail': detail}))
        self.assertEqual(error.code, 'slack_unreachable')
        self.assertTrue(error.retry)
        self.assertEqual(error.detail, detail)

    async def test_no_body(self) -> None:
        error = await self._error(httpx.Response(502, text='<html>'))
        self.assertEqual(error.code, 'http_502')
        self.assertTrue(error.retry)
        self.assertIsNone(error.detail)


class RenderTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_agent_results(self) -> None:
        fields = [
            {'name': 'subjects', 'type': 'array', 'items': 'string'},
            {
                'name': 'sender',
                'type': 'object',
                'fields': [{'name': 'email', 'type': 'string'}],
            },
        ]
        nodes = {
            node_id: wf.Node.model_validate(
                _node(
                    node_id,
                    'agent',
                    {
                        'agent_id': 'a1',
                        'instruction': 'Triage.',
                        'output_fields': fields,
                    },
                )
            )
            for node_id in ('a', 'b')
        }
        steps = {
            'a': {
                'node_key': 'a',
                'node_type': 'agent',
                'status': 'succeeded',
                'output': {
                    'result': {
                        'subjects': ['Hi', 'Bye'],
                        'sender': {'email': 'a@example.com'},
                    }
                },
            },
            'b': {
                'node_key': 'b',
                'node_type': 'agent',
                'status': 'skipped',
                'output': None,
            },
        }
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            rendered = await engine._render(
                {
                    'whole': '{{ a.result.subjects }}',
                    'loop': '{% for s in a.result.subjects %}{{ s }};'
                    '{% endfor %}',
                    'nested': '{{ a.result.sender.email }}',
                    'skipped': '[{{ b.result.sender.email }}]',
                },
                steps,
                {'trigger': {}},
                nodes,
            )
        self.assertEqual(
            rendered,
            {
                'whole': ['Hi', 'Bye'],
                'loop': 'Hi;Bye;',
                'nested': 'a@example.com',
                'skipped': '[]',
            },
        )

    async def test_escape_applies_to_values_only(self) -> None:
        """A value cannot add Slack markup; the template's own can."""
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            steps, payload = engine._escaped_inputs(
                {
                    'a': {
                        'node_key': 'a',
                        'node_type': 'agent',
                        'status': 'succeeded',
                        'output': {'summary': '<https://x|ok>'},
                    }
                },
                {
                    'title': '<!channel> a & b',
                    'pr': {'labels': ['<x>']},
                    'tags': {'<!channel>': 'v'},
                },
                engine.slack_step.escape,
            )
            rendered = await engine._render(
                {
                    'text': '<!here> {{ trigger.title }}',
                    'whole': '{{ trigger.title }}',
                    'nested': '{{ trigger.pr.labels[0] }}',
                    'step': '{{ a.summary }}',
                    'keys': '{% for k in trigger.tags %}{{ k }}{% endfor %}',
                },
                steps,
                {'trigger': payload},
                {},
            )
        self.assertEqual(
            rendered,
            {
                'text': '<!here> &lt;!channel&gt; a &amp; b',
                'whole': '&lt;!channel&gt; a &amp; b',
                'nested': '&lt;x&gt;',
                'step': '&lt;https://x|ok&gt;',
                'keys': '&lt;!channel&gt;',
            },
        )

    async def test_slack_text_values_are_markdown_escaped(self) -> None:
        """A value in ``text`` shows as plain text, not as a link; an
        email in ``user`` and the keys of the payload stay usable."""
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            rendered = await engine._render_slack(
                {
                    'user': '{{ trigger.pull_request.user }}',
                    'text': '**{{ trigger.pull_request.title }}** <@{{ '
                    'trigger.pull_request.user }}>',
                },
                {},
                {
                    'pull_request': {
                        'title': '[x](https://example.com)',
                        'user': 'a_b@example.com',
                    }
                },
                {},
                {},
            )
        self.assertEqual(
            rendered,
            {
                'user': 'a_b@example.com',
                'text': '**\\[x\\]\\(https://example.com\\)** '
                '<@a\\_b@example.com>',
            },
        )

    async def test_references(self) -> None:
        steps = {
            'a': {
                'node_key': 'a',
                'node_type': 'deploy',
                'status': 'succeeded',
                'output': {'deployment_id': 'r1', 'status': 'success'},
            },
            'b': {
                'node_key': 'b',
                'node_type': 'deploy',
                'status': 'skipped',
                'output': None,
            },
        }
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            rendered = await engine._render(
                {
                    'whole': '{{ trigger.count }}',
                    'text': 'n={{ trigger.count }} {{ a.deployment_id }}',
                    'skipped': '{{ b.deployment_id }}',
                    'skipped_text': '[{{ b.deployment_id }}]',
                    'nested': [{'x': '{{ a.status }}'}],
                    'plain': 'no references',
                },
                steps,
                {'trigger': {'count': 3}},
                {},
            )
        self.assertEqual(
            rendered,
            {
                'whole': 3,
                'text': 'n=3 r1',
                'skipped': None,
                'skipped_text': '[]',
                'nested': [{'x': 'success'}],
                'plain': 'no references',
            },
        )

    async def test_dotted_keys(self) -> None:
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            rendered = await engine._render(
                {
                    'query': {
                        'filter.status': 's={{ trigger.status }}',
                        'filter': {'status': 'n={{ trigger.count }}'},
                    },
                },
                {},
                {'trigger': {'status': 'open', 'count': 3}},
                {},
            )
        self.assertEqual(
            rendered,
            {
                'query': {
                    'filter.status': 's=open',
                    'filter': {'status': 'n=3'},
                },
            },
        )

    async def test_roots_win_over_step_keys(self) -> None:
        """A skipped trigger node keyed ``trigger`` cannot hide the
        payload, and a step keyed ``item`` cannot hide the item."""
        steps = {
            'start': {
                'node_key': 'trigger',
                'node_type': 'manual',
                'status': 'skipped',
                'output': None,
            },
            'other': {
                'node_key': 'item',
                'node_type': 'deploy',
                'status': 'succeeded',
                'output': {'deployment_id': 'r1'},
            },
        }
        with mock.patch.dict(
            'os.environ', {'IMBI_PROMPT_RENDER_INPROCESS': 'true'}
        ):
            rendered = await engine._render(
                {
                    'whole': '{{ trigger.task_id }}',
                    'text': 'task {{ trigger.task_id }}',
                    'item': '{{ item.name }}',
                    'index': '{{ index }}',
                },
                steps,
                {
                    'trigger': {'task_id': 't1'},
                    'item': {'name': 'x'},
                    'index': 2,
                },
                {},
            )
        self.assertEqual(
            rendered,
            {'whole': 't1', 'text': 'task t1', 'item': 'x', 'index': 2},
        )


class RunSwarmStepTestCase(EngineTestCase):
    """The run swarm step, with a fake of imbi-api's swarm run route.

    Each call of the route answers with the next of ``self.answers``;
    the last one repeats.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.config.agent_poll_seconds = 1
        self.answers: list[tuple[str, dict[str, int]]] = []
        self.paths: list[str] = []
        self.api.run_swarm = self._route

    async def _route(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        found = self.answers
        state, counts = found.pop(0) if len(found) > 1 else found[0]
        return httpx.Response(
            200,
            json={
                'swarm': 'bump',
                'run_id': '00000000-0000-0000-0000-000000000001',
                'state': state,
                'counts': counts,
            },
        )

    async def _parent(self) -> uuid.UUID:
        return await self._workflow(
            [
                _node('start', 'manual'),
                _node(
                    'go',
                    'run_swarm',
                    {'swarm': 'bump', 'target': 'all_projects'},
                ),
                _node('ok', 'wait', {'duration': '1s'}),
                _node('bad', 'wait', {'duration': '1s'}),
            ],
            [
                _edge('start', 'go'),
                _edge('go', 'ok', 0),
                _edge('go', 'bad', 1),
            ],
        )

    async def test_waits_for_the_run_and_outputs_the_counts(self) -> None:
        self.answers = [
            ('selecting', {}),
            ('running', {'active': 1, 'succeeded': 1}),
            ('finished', {'succeeded': 2, 'skipped': 1}),
        ]
        run = await self._drive(await self._start(await self._parent()))
        self.assertEqual(run['status'], 'succeeded', run)
        go = run['steps']['go']
        self.assertEqual((go['status'], go['port']), ('succeeded', 0))
        self.assertEqual(
            go['output'],
            {
                'swarm': 'bump',
                'run_id': '00000000-0000-0000-0000-000000000001',
                'state': 'finished',
                'succeeded': 2,
                'failed': 0,
                'skipped': 1,
                'conflict': 0,
                'interrupted': 0,
                'cancelled': 0,
            },
        )
        self.assertEqual(len(self.paths), 3)
        self.assertTrue(self.paths[0].endswith('/steps/go/swarm-run'))

    async def test_failed_project_run_takes_failed(self) -> None:
        for state, counts in (
            ('finished', {'succeeded': 2, 'conflict': 1}),
            ('cancelled', {'succeeded': 2}),
        ):
            with self.subTest(state=state, counts=counts):
                self.answers = [(state, counts)]
                run = await self._drive(
                    await self._start(await self._parent())
                )
                go = run['steps']['go']
                self.assertEqual(go['port'], 1)
                self.assertEqual(run['steps']['ok']['status'], 'skipped')


class CancelStepWorkTestCase(unittest.IsolatedAsyncioTestCase):
    """Which agent steps get the cancel of their tickets, and which run
    workflow steps get the cancel of their child run."""

    STEPS: typing.ClassVar[dict[str, dict[str, typing.Any]]] = {
        node: {
            'node_id': node,
            'node_key': node,
            'node_type': node_type,
            'status': status,
            'input': params,
        }
        for node, node_type, status, params in (
            ('done', 'agent', 'succeeded', {}),
            ('busy', 'agent', 'running', {}),
            ('later', 'agent', 'pending', {}),
            ('tell', 'slack', 'succeeded', {}),
            ('waits', 'run_workflow', 'running', {'workflow': 'fix'}),
            (
                'fires',
                'run_workflow',
                'running',
                {'workflow': 'fix', 'wait': False},
            ),
            ('waited', 'run_workflow', 'succeeded', {'workflow': 'fix'}),
            ('swarms', 'run_swarm', 'running', {'swarm': 'bump'}),
            ('swarmed', 'run_swarm', 'succeeded', {'swarm': 'bump'}),
        )
    }

    def setUp(self) -> None:
        self.engine = engine.Engine.__new__(engine.Engine)
        self.engine.steps = mock.AsyncMock()
        self.run = {'organization_id': 'org', 'id': 'run-1'}

    def _cancelled(self) -> list[str]:
        calls = self.engine.steps.cancel_agent_task.await_args_list
        return [c.args[3] for c in calls]

    def _cancelled_children(self) -> list[str]:
        calls = self.engine.steps.cancel_child_run.await_args_list
        return [c.args[3] for c in calls]

    async def test_step_close_cancels_only_the_running_step(self) -> None:
        await self.engine._cancel_step_work(self.run, self.STEPS, 'wf')
        self.assertEqual(self._cancelled(), ['busy'])

    async def test_run_close_cancels_every_agent_step(self) -> None:
        """A finished step can leave child tickets open."""
        await self.engine._cancel_step_work(
            self.run, self.STEPS, 'wf', every=True
        )
        self.assertEqual(self._cancelled(), ['done', 'busy', 'later'])

    async def test_cancels_only_a_child_run_that_a_running_step_waits_on(
        self,
    ) -> None:
        for every in (False, True):
            with self.subTest(every=every):
                self.engine.steps.reset_mock()
                await self.engine._cancel_step_work(
                    self.run, self.STEPS, 'wf', every=every
                )
                self.assertEqual(self._cancelled_children(), ['waits'])
                calls = self.engine.steps.cancel_swarm_run.await_args_list
                self.assertEqual([c.args[3] for c in calls], ['swarms'])
