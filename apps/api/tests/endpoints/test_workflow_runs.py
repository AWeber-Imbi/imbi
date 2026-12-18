"""Tests for the workflow run endpoints (ADR 0021).

These run against the live Postgres that ``root:services`` boots. The
engine is not running: a started run stays ``queued``.
"""

import asyncio
import collections.abc
import datetime
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import httpx
from slack_sdk import errors as slack_errors
from valkey import asyncio as valkey_asyncio

from apps.api.tests import secret_support, support
from imbi.api import (
    email,
    harness,
    initiatives,
    models,
    secret_broker,
    swarms,
    tickets,
    workflows,
)
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import agents, project_deployments, workflow_runs
from imbi.api.endpoints.initiatives import InitiativeWrite
from imbi.api.workflows import manual, sweeper
from imbi.api.workflows import tickets as workflow_tickets
from imbi.common import graph, slack_threads
from imbi.common import settings as imbi_settings
from imbi.common.plugins import base as plugin_base
from imbi.common.workflows import graph as wf
from imbi.common.workflows import runtime
from imbi.common.workflows.registry import agent as agent_step

PERMISSIONS = frozenset(
    {
        'workflow:read',
        'workflow:create',
        'workflow:write',
        'workflow:delete',
        'workflow:run',
        'project:deployment:write',
    }
)

RUNTIME_TABLES = ('runs', 'step_runs', 'run_events', 'side_effects')


def _node(
    node_id: str, step: str, params: dict[str, typing.Any] | None = None
) -> dict[str, typing.Any]:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id.title(),
        'position': {'x': 0, 'y': 0},
        'params': params or {},
    }


def _graph(team: str, project: str) -> dict[str, typing.Any]:
    """wait -> model decision -> deploy -> email, and an email branch."""
    email = {
        'to': [{'kind': 'team', 'id': team}],
        'subject': 'Shipped',
        'body': 'Shipped',
    }
    return {
        'nodes': [
            _node(
                'start',
                'manual',
                {'inputs': [{'name': 'version', 'type': 'string'}]},
            ),
            _node('pause', 'wait', {'duration': '10m'}),
            _node(
                'decide',
                'model_decision',
                {
                    'model_id': 'jev',
                    'prompt': 'Ship {{ trigger.version }}?',
                    'branches': ['ship', 'hold'],
                },
            ),
            _node(
                'ship',
                'deploy',
                {
                    'project_id': project,
                    'environment': 'staging',
                    'version': '{{ trigger.version }}',
                },
            ),
            _node('hold', 'email', email),
            _node('tell', 'email', email),
        ],
        'edges': [
            {'source': 'start', 'port': 0, 'target': 'pause'},
            {'source': 'pause', 'port': 0, 'target': 'decide'},
            {'source': 'decide', 'port': 0, 'target': 'ship'},
            {'source': 'decide', 'port': 1, 'target': 'hold'},
            {'source': 'ship', 'port': 0, 'target': 'tell'},
        ],
    }


class HeldRunStore(workflows.RunStore):
    """Leases each new run to no one in the transaction that writes it.

    Engines of other worktrees share the test database; without this
    they claim and execute the runs that these tests leave queued.
    """

    async def _write(
        self, conn: typing.Any, run: workflows.NewRun
    ) -> tuple[workflows.Row, bool]:
        row, created = await super()._write(conn, run)
        if created:
            await conn.execute(
                'INSERT INTO workflow_runtime.leases'
                ' (run_id, worker_id, expires_at)'
                " VALUES (%s, 'test-hold', NOW() + INTERVAL '1 hour')",
                (row['id'],),
            )
        return row, created


class WorkflowRunTestCase(support.InternalServiceTestCase):
    async def agent_account(self, agent: str) -> str:
        """Return the service account of ``agent``, with a role that can
        make tickets."""
        account = await agents.service_account_slug(self.graph, agent)
        assert account is not None
        role = f'role-{uuid.uuid4().hex[:8]}'
        await self.grant_role(
            role,
            'ticket:create',
            '(:ServiceAccount {{slug: {slug}}})',
            slug=account,
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': role},
            ['ok'],
        )
        return account

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:10]
        self.org = f'wfr-{suffix}'
        self.team = f'team-{suffix}'
        self.project = f'proj-{suffix}'
        self.email = f'dev-{suffix}@example.com'
        # The decision model of :func:`_graph`, which names it by slug.
        self.model = f'jev-{suffix}'
        self.base = f'/organizations/{self.org}/workflows'
        await graph.initialize()
        await workflows.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.store = workflows.WorkflowStore(self.pool)
        self.runs = HeldRunStore(self.pool)
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: 'Ops'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'Dev', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (p:Project {{id: {project}, slug: {project}, name: 'P'}})
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (m:AIModel {{id: {model}, slug: 'jev',
                                model_type: 'decision', enabled: true}})
            CREATE (m)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'team': self.team,
                'email': self.email,
                'project': self.project,
                'model': self.model,
            },
            ['id'],
        )
        user = models.User(
            id=self.email,
            email=self.email,
            display_name='Dev',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='test-session',
                auth_method='jwt',
                permissions=set(PERMISSIONS),
            )

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[workflows._inject_store] = lambda: self.store
        # Activation and delete read the Secret Grants of the workflow.
        await secret_broker.initialize()
        self.secret_store = secret_broker.store.SecretStore(self.pool)
        overrides[secret_broker._inject_store] = lambda: self.secret_store
        # Activation reads the swarm store for a run_swarm step.
        overrides[swarms._inject_store] = lambda: swarms.SwarmStore(self.pool)
        overrides[workflows.run_store] = lambda: self.runs
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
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
                    self.project,
                    self.model,
                ]
            },
            ['ok'],
        )
        await secret_support.delete_secrets(self.pool, self.org)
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
        *,
        activate: bool = True,
        name: str = 'Deploy guard',
        settings: dict[str, typing.Any] | None = None,
        who: str | None = None,
    ) -> str:
        graph_ = _graph(self.team, self.project)
        if who is not None:
            graph_['nodes'][0]['params']['who'] = who
        response = await self.client.post(
            self.base + '/',
            json={
                'name': name,
                'owner_team_slug': self.team,
                'graph': graph_,
                'settings': settings or {},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        url = f'{self.base}/{response.json()["slug"]}'
        if activate:
            response = await self.client.post(f'{url}/activate')
            self.assertEqual(response.status_code, 200, response.text)
        return url

    async def _workflow_id(self, url: str) -> uuid.UUID:
        row = await self.store.get(self.org, url.rsplit('/', 1)[1])
        assert row is not None
        return row['id']

    async def _forget(self, key: str) -> None:
        """Delete the side effects whose caller key contains ``key``."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.side_effects WHERE key LIKE %s',
                (f'%{key}%',),
            )

    async def _counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        async with self.pool.connection() as conn:
            for table in RUNTIME_TABLES:
                cur = await conn.execute(
                    f'SELECT COUNT(*) FROM workflow_runtime.{table}'
                )
                row = await cur.fetchone()
                counts[table] = row[0] if row else 0
        return counts

    async def make_initiative(
        self, tasks: tickets.TicketStore, roles: dict[str, str]
    ) -> None:
        """Make the initiative ``LEADS`` with these roles."""
        row = await initiatives.create(
            self.graph,
            self.org,
            InitiativeWrite(
                key='LEADS', name='Leads', kind='stream', roles=roles
            ).model_dump(),
            initiatives.Actor('human', self.email),
            {},
        )

        async def cleanup() -> None:
            async with tasks._pool.connection() as conn:
                await conn.execute(
                    'UPDATE tickets.tickets SET initiative_id = NULL'
                    ' WHERE organization_id = %s',
                    (self.org,),
                )
                await conn.execute(
                    'DELETE FROM tickets.initiatives WHERE id = %s',
                    (row['id'],),
                )
            await self.graph.execute(
                'MATCH (i:Initiative {{id: {id}}}) DETACH DELETE i'
                ' RETURN 1 AS ok',
                {'id': str(row['id'])},
                ['ok'],
            )

        self.addAsyncCleanup(cleanup)


class TestRunTestCase(WorkflowRunTestCase):
    async def test_test_run_sends_nothing_and_writes_nothing(self) -> None:
        url = await self._workflow()
        before = await self._counts()
        with (
            mock.patch('imbi.api.email.client.EmailClient.send_email') as send,
            mock.patch('imbi.common.llm.typesafe.decide') as decide,
            mock.patch.object(
                project_deployments, '_trigger_deployment'
            ) as deploy,
        ):
            response = await self.client.post(f'{url}/test-runs')
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(
                [s['node_id'] for s in body['steps']],
                ['start', 'pause', 'decide', 'ship', 'tell'],
            )
            self.assertEqual(body['skipped'], ['hold'])
            ship = body['steps'][3]
            self.assertEqual(ship['port_name'], 'Succeeded')
            self.assertEqual(ship['output']['deployment_id'], 'sample')

            response = await self.client.post(
                f'{url}/test-runs', json={'ports': {'decide': 1}}
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(
                [s['node_id'] for s in body['steps']],
                ['start', 'pause', 'decide', 'hold'],
            )
            self.assertEqual(sorted(body['skipped']), ['ship', 'tell'])

            response = await self.client.post(
                f'{url}/test-runs', json={'ports': {'decide': 5}}
            )
            self.assertEqual(response.status_code, 422)
        send.assert_not_called()
        decide.assert_not_called()
        deploy.assert_not_called()
        self.assertEqual(await self._counts(), before)

    def test_simulate_without_a_trigger_is_422(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as raised:
            workflow_runs.simulate(wf.Graph(), None, {})
        self.assertEqual(raised.exception.status_code, 422)

    def test_simulate_runs_a_for_each_body_once(self) -> None:
        wf_graph = wf.Graph.model_validate(
            {
                'nodes': [
                    _node('start', 'manual'),
                    _node('each', 'for_each', {'items': '{{ trigger.x }}'}),
                    _node('check', 'condition', {'conditions': []}),
                    _node('tell', 'wait', {'duration': '1s'}),
                    _node('after', 'wait', {'duration': '1s'}),
                    _node('alert', 'wait', {'duration': '1s'}),
                ],
                'edges': [
                    {'source': 'start', 'port': 0, 'target': 'each'},
                    {'source': 'each', 'port': 0, 'target': 'check'},
                    {'source': 'check', 'port': 1, 'target': 'tell'},
                    {'source': 'each', 'port': 1, 'target': 'after'},
                    {'source': 'each', 'port': 2, 'target': 'alert'},
                ],
            }
        )
        result = workflow_runs.simulate(wf_graph, None, {})
        self.assertEqual(
            [(s.node_id, s.port_name) for s in result.steps],
            [
                ('start', ''),
                ('check', 'True'),
                ('each', 'Done'),
                ('after', ''),
            ],
        )
        self.assertEqual(sorted(result.skipped), ['alert', 'tell'])
        gated = wf_graph.model_copy(
            update={
                'nodes': [
                    *wf_graph.nodes,
                    wf.Node.model_validate(
                        _node('gate', 'condition', {'conditions': []})
                    ),
                ],
                'edges': [
                    {'source': 'start', 'port': 0, 'target': 'gate'},
                    {'source': 'gate', 'port': 0, 'target': 'each'},
                    *wf_graph.edges[1:],
                ],
            }
        )
        gated = wf.Graph.model_validate(gated.model_dump())
        result = workflow_runs.simulate(gated, None, {'gate': 1})
        self.assertEqual(
            sorted(result.skipped),
            ['after', 'alert', 'check', 'each', 'tell'],
        )
        result = workflow_runs.simulate(
            wf_graph, None, {'each': 2, 'check': 1}
        )
        self.assertEqual(
            [(s.node_id, s.port_name) for s in result.steps],
            [
                ('start', ''),
                ('check', 'False'),
                ('tell', ''),
                ('each', 'Failed'),
                ('alert', ''),
            ],
        )

    async def test_test_run_refuses_errors(self) -> None:
        response = await self.client.post(
            self.base + '/',
            json={'name': 'Empty', 'owner_team_slug': self.team},
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.post(f'{self.base}/empty/test-runs')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()['detail']['error'], 'validation_failed'
        )


class ManualRunTestCase(WorkflowRunTestCase):
    async def test_start_list_get_cancel(self) -> None:
        url = await self._workflow()
        headers = {'Idempotency-Key': 'k1'}
        response = await self.client.post(
            f'{url}/runs',
            json={'inputs': {'version': '1.2.3'}},
            headers=headers,
        )
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['status'], 'queued')
        self.assertEqual(run['payload'], {'version': '1.2.3'})
        self.assertEqual(run['origin_kind'], 'human')
        self.assertEqual(run['origin_id'], self.email)
        self.assertEqual(run['trigger_node_id'], 'start')
        self.assertEqual(run['version'], 1)

        response = await self.client.post(
            f'{url}/runs',
            json={'inputs': {'version': '9.9.9'}},
            headers=headers,
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['id'], run['id'])

        response = await self.client.get(f'{url}/runs')
        self.assertEqual([r['id'] for r in response.json()], [run['id']])

        response = await self.client.get(f'{url}/runs/{run["id"]}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['steps'], [])

        response = await self.client.get(f'{url}/runs/{uuid.uuid4()}')
        self.assertEqual(response.status_code, 404)

        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 409)

        response = await self.client.post(f'{url}/runs/{run["id"]}/cancel')
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(response.json()['cancel_requested'])

        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'cancelled'"
                ' WHERE id = %s',
                (run['id'],),
            )
        response = await self.client.post(f'{url}/runs/{run["id"]}/cancel')
        self.assertEqual(response.status_code, 409)

    async def test_one_key_starts_one_run_per_workflow(self) -> None:
        """One webhook delivery can start runs of two workflows."""

        def new_run(workflow_id: uuid.UUID) -> workflows.NewRun:
            return workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow_id,
                version=1,
                trigger_node_id='hook',
                origin_kind='webhook',
                origin_id='wh-1',
                origin={},
                idempotency_key='delivery-1',
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )

        first = await self._workflow_id(await self._workflow(name='Guard A'))
        second = await self._workflow_id(await self._workflow(name='Guard B'))
        a, created_a = await self.runs.create(new_run(first))
        b, created_b = await self.runs.create(new_run(second))
        again, created_again = await self.runs.create(new_run(first))
        self.assertTrue(created_a and created_b)
        self.assertNotEqual(a['id'], b['id'])
        self.assertEqual(b['workflow_id'], second)
        self.assertFalse(created_again)
        self.assertEqual(again['id'], a['id'])

    async def test_delete_waits_for_a_run_being_written(self) -> None:
        """A delete and a new run serialize on the workflow row."""
        url = await self._workflow()
        workflow_id = await self._workflow_id(url)
        new_run = workflows.NewRun(
            organization_id=self.org,
            workflow_id=workflow_id,
            version=1,
            trigger_node_id='start',
            origin_kind='human',
            origin_id=self.email,
            origin={},
            idempotency_key=None,
            payload={'version': '1'},
            concurrency_key=None,
            activated_by=self.email,
        )
        async with self.pool.connection() as conn, conn.transaction():
            # The lock a delete takes before its open-run check.
            await conn.execute(
                'SELECT 1 FROM workflows.workflows WHERE id = %s FOR UPDATE',
                (workflow_id,),
            )
            create = asyncio.create_task(self.runs.create(new_run))
            await asyncio.sleep(0.3)
            self.assertFalse(create.done())
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE id = %s', (workflow_id,)
            )
        with self.assertRaises(workflows.NotActive):
            await create

    async def test_service_account_starts_a_manual_trigger(self) -> None:
        open_url = await self._workflow(name='Open', who='anyone')
        team_url = await self._workflow()

        account = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='deploy-bot', display_name='Deploy bot'
            ),
            auth_method='client_credentials',
            permissions=set(PERMISSIONS),
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: account
        overrides[organizations.member_org_id] = lambda: self.org
        body = {'inputs': {'version': '1'}}

        response = await self.client.post(f'{open_url}/runs', json=body)
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['origin_kind'], 'service_account')
        self.assertEqual(run['origin_id'], 'deploy-bot')
        self.assertEqual(run['trigger_node_id'], 'start')

        # A service account is not a member of the owner team.
        response = await self.client.post(f'{team_url}/runs', json=body)
        self.assertEqual(response.status_code, 403, response.text)

        response = await self.client.post(
            f'{open_url}/runs',
            json=body,
            headers={'X-Imbi-Scheduled-Task': 'task-1'},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'origin_forbidden'
        )

    async def test_empty_concurrency_key_input_is_422(self) -> None:
        url = await self._workflow(
            settings={
                'concurrency_mode': 'one_per_key',
                'concurrency_key': '{{ trigger.version }}',
            }
        )
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': ''}}
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_person_bypasses_dedupe_and_their_run_counts(self) -> None:
        url = await self._workflow(
            settings={'dedupe_key': 'v{{ trigger.version }}'}
        )
        made = []
        for key in ('k1', 'k2'):
            response = await self.client.post(
                f'{url}/runs',
                json={'inputs': {'version': '1.2.3'}},
                headers={'Idempotency-Key': key},
            )
            self.assertEqual(response.status_code, 202, response.text)
            made.append(response.json())
        self.assertEqual([r['status'] for r in made], ['queued', 'queued'])
        self.assertEqual(made[1]['dedupe_key'], 'v1.2.3')
        # A later run that a service starts is a duplicate of it.
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=await self._workflow_id(url),
                version=1,
                trigger_node_id='start',
                origin_kind='schedule',
                origin_id='task',
                origin={},
                idempotency_key='fire-1',
                payload={'version': '1.2.3'},
                concurrency_key=None,
                activated_by=self.email,
                dedupe_key='v1.2.3',
                skip_duplicate=True,
            )
        )
        self.assertEqual(row['status'], 'skipped')
        self.assertEqual(str(row['duplicate_of']), made[1]['id'])

    async def test_person_run_counts_for_a_webhook_run_of_a_project(
        self,
    ) -> None:
        url = await self._workflow(
            settings={'dedupe_key': 'v{{ trigger.version }}'}
        )
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1.2.3'}}
        )
        self.assertEqual(response.status_code, 202, response.text)
        person = response.json()
        self.assertNotIn('project_id', person['origin'])
        row, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=await self._workflow_id(url),
                version=1,
                trigger_node_id='start',
                origin_kind='webhook',
                origin_id='hook',
                origin={'kind': 'webhook', 'project_id': 'p1'},
                idempotency_key='d-1:p1',
                payload={'version': '1.2.3', 'project': 'p1'},
                concurrency_key=None,
                activated_by=self.email,
                dedupe_key='v1.2.3',
                skip_duplicate=True,
                project_id='p1',
            )
        )
        self.assertEqual(row['status'], 'skipped')
        self.assertEqual(str(row['duplicate_of']), person['id'])

    async def test_manual_run_without_the_dedupe_value_stores_no_key(
        self,
    ) -> None:
        # The manual trigger has no ``payload`` input, and activation
        # does not need it to.
        url = await self._workflow(
            settings={'dedupe_key': '{{ trigger.payload.sha }}'}
        )
        for key in ('k1', 'k2'):
            response = await self.client.post(
                f'{url}/runs',
                json={'inputs': {'version': '1'}},
                headers={'Idempotency-Key': key},
            )
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()['status'], 'queued')
            self.assertIsNone(response.json()['dedupe_key'])

    async def test_cancel_needs_the_start_gate(self) -> None:
        url = await self._workflow()
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        run_id = response.json()['id']
        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )
        response = await self.client.post(f'{url}/runs/{run_id}/cancel')
        self.assertEqual(response.status_code, 403, response.text)
        run = await self.client.get(f'{url}/runs/{run_id}')
        self.assertFalse(run.json()['cancel_requested'])

        user = models.User(
            id=self.email,
            email=self.email,
            display_name='Dev',
            is_active=True,
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            lambda: permissions.AuthContext(
                user=user, auth_method='jwt', permissions=set(PERMISSIONS)
            )
        )
        response = await self.client.post(f'{url}/runs/{run_id}/cancel')
        self.assertEqual(response.status_code, 202, response.text)

    async def test_refusals(self) -> None:
        url = await self._workflow(activate=False)
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        self.assertEqual(response.status_code, 409)
        await self.client.post(f'{url}/activate')

        for inputs in ({}, {'version': 1}, {'version': '1', 'other': 'x'}):
            response = await self.client.post(
                f'{url}/runs', json={'inputs': inputs}
            )
            self.assertEqual(response.status_code, 422, inputs)

        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}, 'trigger': 'x'}
        )
        self.assertEqual(response.status_code, 422)

        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email},
            ['ok'],
        )
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        self.assertEqual(response.status_code, 403, response.text)


class DeployIdempotencyTestCase(WorkflowRunTestCase):
    """The deploy endpoint's ``Idempotency-Key`` (ADR 0021)."""

    async def _deploy(
        self, key: str
    ) -> project_deployments.DeploymentTriggerResponse:
        return await project_deployments.trigger_deployment(
            org_slug=self.org,
            project_id='p1',
            body=project_deployments.DeployActionRequest(
                action='deploy', environment='staging', committish='abc'
            ),
            background=fastapi.BackgroundTasks(),
            db=typing.cast(typing.Any, None),
            valkey_client=None,
            auth=permissions.AuthContext(auth_method='client_credentials'),
            idempotency_key=key,
        )

    async def test_repeat_returns_first_response(self) -> None:
        key = f'run-{uuid.uuid4()}:ship'
        response = project_deployments.DeploymentTriggerResponse(
            run=plugin_base.DeploymentRun(run_id='r1', status='queued'),
            plugin_id='p',
            plugin_slug='github',
        )
        self.addAsyncCleanup(self._forget, key)
        with (
            mock.patch.object(
                project_deployments, 'run_store', return_value=self.runs
            ),
            mock.patch.object(
                project_deployments,
                '_trigger_deployment',
                mock.AsyncMock(return_value=response),
            ) as dispatch,
        ):
            first = await self._deploy(key)
            second = await self._deploy(key)
        self.assertEqual(dispatch.await_count, 1)
        self.assertEqual(second, first)

    async def test_key_released_during_a_repeat_is_409(self) -> None:
        """A repeat whose first call was refused between the repeat's
        INSERT and its SELECT gets outcome_unknown, not a 500."""
        key = f'run-{uuid.uuid4()}:ship'
        self.addAsyncCleanup(self._forget, key)
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key) VALUES (%s)',
                (workflows.runs.side_effect_key('a', 'deployment', key),),
            )
        call = mock.AsyncMock()
        with (
            mock.patch.object(workflows.RunStore, '_all', return_value=[]),
            self.assertRaises(fastapi.HTTPException) as raised,
        ):
            await self.runs.once('a', 'deployment', key, call)
        self.assertEqual(raised.exception.status_code, 409)
        call.assert_not_awaited()

    async def test_refusal_forgets_and_unknown_is_409(self) -> None:
        key = f'run-{uuid.uuid4()}:ship'
        self.addAsyncCleanup(self._forget, key)
        with (
            mock.patch.object(
                project_deployments, 'run_store', return_value=self.runs
            ),
            mock.patch.object(
                project_deployments,
                '_trigger_deployment',
                mock.AsyncMock(side_effect=fastapi.HTTPException(400)),
            ) as dispatch,
        ):
            for _ in range(2):
                with self.assertRaises(fastapi.HTTPException):
                    await self._deploy(key)
            self.assertEqual(dispatch.await_count, 2)

            dispatch.side_effect = fastapi.HTTPException(502)
            with self.assertRaises(fastapi.HTTPException):
                await self._deploy(key)
            with self.assertRaises(fastapi.HTTPException) as raised:
                await self._deploy(key)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            typing.cast(dict[str, str], raised.exception.detail)['error'],
            'outcome_unknown',
        )
        self.assertEqual(dispatch.await_count, 3)


class EngineEmailTestCase(WorkflowRunTestCase):
    """The engine-only email routes."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.url = await self._workflow()
        response = await self.client.post(
            f'{self.url}/runs', json={'inputs': {'version': '1'}}
        )
        self.run_id = response.json()['id']
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input)'
                " VALUES (%s, 'tell', 'tell', 'email', 'Tell', 'running',"
                ' %s)',
                (
                    self.run_id,
                    workflows.runs.pg_json.Jsonb(
                        {
                            'to': [{'kind': 'team', 'id': self.team}],
                            'subject': 'Shipped 1',
                            'body': 'Deployment r1',
                        }
                    ),
                ),
            )
        self.sent: list[typing.Any] = []

        #: Addresses whose send fails.
        self.failing: set[str] = set()

        async def send_email(message: typing.Any) -> typing.Any:
            self.sent.append(message)
            failed = message.to_email in self.failing
            return mock.Mock(status='failed' if failed else 'sent')

        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        self.user_auth = overrides[permissions.get_current_user]
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        mailer = (mock.Mock(send_email=send_email), email.TemplateManager())
        overrides[workflow_runs._email_client] = lambda: mailer
        patcher = mock.patch.object(email, '_save_audit', mock.AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self._forget, str(self.run_id))

    async def test_step_email_once(self) -> None:
        url = f'{self.url}/runs/{self.run_id}/steps/tell/email'
        headers = {'Idempotency-Key': f'{self.run_id}:k'}
        for _ in range(2):
            response = await self.client.post(url, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json(), {'recipients': [self.email], 'failed': []}
            )
        self.assertEqual(
            [(m.to_email, m.subject, m.text_body) for m in self.sent],
            [(self.email, 'Shipped 1', 'Shipped 1\n\nDeployment r1\n')],
        )

        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/start/email',
            headers=headers,
        )
        self.assertEqual(response.status_code, 404)

    async def test_partial_send_reaches_everyone_once(self) -> None:
        other = f'other-{uuid.uuid4().hex[:8]}@example.com'
        self.addAsyncCleanup(self._delete_user, other)
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'Other', is_active: true}})
            CREATE (u)-[:MEMBER_OF]->(t)
            RETURN 1 AS ok
            """,
            {'team': self.team, 'email': other},
            ['ok'],
        )
        self.failing.add(self.email)
        url = f'{self.url}/runs/{self.run_id}/steps/tell/email'
        headers = {'Idempotency-Key': f'{self.run_id}:k'}
        for _ in range(2):
            response = await self.client.post(url, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json(),
                {'recipients': [other], 'failed': [self.email]},
            )
        self.assertEqual(
            sorted(m.to_email for m in self.sent), sorted([self.email, other])
        )

    async def _delete_user(self, address: str) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) DETACH DELETE u RETURN 1 AS ok',
            {'email': address},
            ['ok'],
        )

    async def test_one_key_on_two_routes_does_not_meet(self) -> None:
        headers = {'Idempotency-Key': f'{self.run_id}:k'}
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/tell/email', headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed'"
                ' WHERE id = %s',
                (self.run_id,),
            )
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/failure-notice', headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [m.subject for m in self.sent],
            ['Shipped 1', 'Workflow Deploy guard failed'],
        )

    async def test_only_the_engine(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/tell/email',
            headers={'Idempotency-Key': 'x'},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.sent, [])

    async def test_failure_notice(self) -> None:
        url = f'{self.url}/runs/{self.run_id}/failure-notice'
        headers = {'Idempotency-Key': f'{self.run_id}:k'}
        response = await self.client.post(url, headers=headers)
        self.assertEqual(response.status_code, 409)
        task_id = str(uuid.uuid4())
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                " error = 'outcome_unknown', failed_step = %s WHERE id = %s",
                (
                    workflows.runs.pg_json.Jsonb(
                        {
                            'node_key': 'review',
                            'title': 'Review',
                            'node_type': 'agent',
                            'attempt': 2,
                            'error': 'agent_failed: secret task content',
                            'output': {
                                'task_id': task_id,
                                'outcome': 'failed',
                            },
                        }
                    ),
                    self.run_id,
                ),
            )
        with mock.patch.object(
            workflow_runs.api_settings, 'get_server_config'
        ) as config:
            config.return_value.ui_url = 'https://imbi.example.com'
            response = await self.client.post(url, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {'recipients': [self.email], 'failed': []}
        )
        self.assertEqual(self.sent[0].subject, 'Workflow Deploy guard failed')
        slug = self.url.rsplit('/', 1)[1]
        self.assertEqual(
            self.sent[0].text_body,
            'Workflow Deploy guard failed\n'
            'Status: Failure\n\n'
            'Imbi stopped this run. Open the run to see the full log.\n\n'
            f'Run: {self.run_id}\n'
            'Failed step: Review (agent, attempt 2)\n'
            f'Agent task: {task_id}\n'
            'Outcome: failed\n\n'
            'Error: agent_failed\n\n'
            'View run: https://imbi.example.com/agents/workflows/'
            f'{slug}/runs/{self.run_id}\n\n'
            '--\n'
            'You got this email because your team owns this workflow.\n',
        )
        self.assertNotIn('secret task content', self.sent[0].html_body)


#: The first line of each message of the slack step in these tests.
SENT = '_Sent by workflow Deploy guard_\n'


class EngineSlackTestCase(WorkflowRunTestCase):
    """The engine-only Slack route."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.url = await self._workflow()
        response = await self.client.post(
            f'{self.url}/runs', json={'inputs': {'version': '1'}}
        )
        self.run_id = response.json()['id']
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input)'
                " VALUES (%s, 'post', 'post', 'slack', 'Post', 'running',"
                " %s), (%s, 'tell', 'tell', 'email', 'Tell', 'running',"
                " '{}')",
                (
                    self.run_id,
                    workflows.runs.pg_json.Jsonb(
                        {'channel': 'C0123456789', 'text': '*Shipped* 1'}
                    ),
                    self.run_id,
                ),
            )
        self.token = 'xoxb-test'
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        self.user_auth = overrides[permissions.get_current_user]
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        overrides[workflow_runs._slack_token] = lambda: self.token
        self.slack = mock.Mock()
        self.slack.chat_postMessage = mock.AsyncMock(
            return_value={
                'ok': True,
                'channel': 'C0123456789',
                'ts': '1700000000.000100',
            }
        )
        self.slack.chat_getPermalink = mock.AsyncMock(
            return_value={
                'ok': True,
                'permalink': 'https://example.slack.com/archives/x',
            }
        )
        patcher = mock.patch.object(
            workflow_runs.slack_client,
            'AsyncWebClient',
            return_value=self.slack,
        )
        self.client_class = patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self._forget, str(self.run_id))
        self.post_url = f'{self.url}/runs/{self.run_id}/steps/post/slack'
        self.headers = {'Idempotency-Key': f'{self.run_id}:post'}
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.other_org = f'{self.org}-other'
        self.addAsyncCleanup(self._cleanup_tasks)
        overrides[tickets._inject_store] = lambda: self.tasks

    def _linked(self, ticket: str = '') -> str:
        """Return the first line of a message when ``IMBI_UI_URL`` is
        set: the workflow links to the run, ``ticket`` to the ticket."""
        base = 'https://imbi.example.com'
        line = (
            f'Sent by workflow [Deploy guard]({base}/agents/workflows/'
            f'deploy-guard/runs/{self.run_id})'
        )
        if ticket:
            line += f' for [{ticket}]({base}/tickets/{self.org}/{ticket})'
        return f'_{line}_\n'

    async def test_ticket_run_links_the_ticket(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET origin_kind = %s,'
                ' origin = %s WHERE id = %s',
                (
                    'ticket_state_changed',
                    workflows.runs.pg_json.Jsonb({'task_id': 'T-7'}),
                    self.run_id,
                ),
            )
        config = mock.Mock(ui_url='https://imbi.example.com')
        with mock.patch.object(
            workflow_tickets.settings, 'get_server_config', return_value=config
        ):
            response = await self.client.post(
                self.post_url, headers=self.headers
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.slack.chat_postMessage.await_args.kwargs['markdown_text'],
            self._linked('T-7') + '*Shipped* 1',
        )

    async def _cleanup_tasks(self) -> None:
        async with self.task_pool.connection() as conn:
            for table in (
                'ticket_projects',
                'tickets',
                'ticket_id_sequences',
            ):
                await conn.execute(
                    f'DELETE FROM tickets.{table}'
                    ' WHERE organization_id = ANY(%s)',
                    ([self.org, self.other_org],),
                )
        await self.task_pool.close()

    async def _make_task(self, org: str, title: str) -> str:
        task, _ = await self.tasks.create(
            tickets.NewTask(
                organization_id=org,
                agent_id='fixer',
                agent_version=1,
                prompt_version=None,
                service_account_id='sa',
                title=title,
                description='Fix it.',
                origin_kind='human',
                origin_id=self.email,
                origin={'kind': 'human'},
                idempotency_key=None,
                owner=self.email,
                budget=None,
                projects=[(self.project, self.project)],
            ),
            tickets.Actor('human', self.email, 'web'),
            {},
        )
        return str(task['short_id'])

    async def _post_with_ticket(self, ticket: str) -> httpx.Response:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'post'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {
                            'channel': 'C0123456789',
                            'text': '*Done*',
                            'ticket': ticket,
                        }
                    ),
                    self.run_id,
                ),
            )
        config = mock.Mock(ui_url='https://imbi.example.com')
        with mock.patch.object(
            workflow_tickets.settings, 'get_server_config', return_value=config
        ):
            return await self.client.post(self.post_url, headers=self.headers)

    async def test_ticket_block_escapes_the_task(self) -> None:
        short_id = await self._make_task(self.org, '<!channel> & fix')
        response = await self._post_with_ticket(short_id)
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='C0123456789',
            markdown_text=self._linked()
            + f'*Done*\n\n**[{short_id}: &lt;!channel&gt; &amp; fix]'
            f'(https://imbi.example.com/tickets/{self.org}/{short_id})**'
            f'\nStatus: queued | Outcome: none | Project: {self.project}',
            thread_ts=None,
        )

    async def test_missing_ticket_fails(self) -> None:
        response = await self._post_with_ticket('T-999')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'ticket_not_found'}
        )
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_ticket_of_another_org_fails(self) -> None:
        short_id = await self._make_task(self.other_org, 'Other')
        response = await self._post_with_ticket(short_id)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'ticket_not_found'}
        )
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_posts_once(self) -> None:
        for _ in range(2):
            response = await self.client.post(
                self.post_url, headers=self.headers
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json(),
                {
                    'channel': 'C0123456789',
                    'ts': '1700000000.000100',
                    'permalink': 'https://example.slack.com/archives/x',
                    'error': None,
                },
            )
        self.client_class.assert_called_once_with(
            token='xoxb-test', timeout=20, retry_handlers=[]
        )
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='C0123456789',
            markdown_text=SENT + '*Shipped* 1',
            thread_ts=None,
        )
        self.slack.chat_getPermalink.assert_awaited_once_with(
            channel='C0123456789', message_ts='1700000000.000100'
        )

    async def test_permalink_failure_is_not_fatal(self) -> None:
        self.slack.chat_getPermalink.side_effect = slack_errors.SlackApiError(
            'refused', {'ok': False, 'error': 'ratelimited'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['ts'], '1700000000.000100')
        self.assertIsNone(response.json()['permalink'])

    async def test_slack_error_is_the_result(self) -> None:
        self.slack.chat_postMessage.side_effect = slack_errors.SlackApiError(
            'refused', {'ok': False, 'error': 'not_in_channel'}
        )
        for _ in range(2):
            response = await self.client.post(
                self.post_url, headers=self.headers
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json(),
                {
                    'channel': 'C0123456789',
                    'ts': None,
                    'permalink': None,
                    'error': 'not_in_channel',
                },
            )
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_transport_error_keeps_the_key(self) -> None:
        self.slack.chat_postMessage.side_effect = TimeoutError()
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_unreachable'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'outcome_unknown')
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_ambiguous_slack_error_keeps_the_key(self) -> None:
        """``internal_error`` can come after Slack posted."""
        self.slack.chat_postMessage.side_effect = slack_errors.SlackApiError(
            'failed', {'ok': False, 'error': 'internal_error'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_unreachable'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'outcome_unknown')
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_slack_5xx_keeps_the_key(self) -> None:
        """slack_sdk gives a 5xx with an HTML body no error code."""
        response = mock.Mock(status_code=503)
        response.get.return_value = None
        self.slack.chat_postMessage.side_effect = slack_errors.SlackApiError(
            'failed', response
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_unreachable'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 409, response.text)

    async def test_slack_raw_response_keeps_the_key(self) -> None:
        """A body that is not JSON comes with the raw HTTP response."""
        self.slack.chat_postMessage.side_effect = slack_errors.SlackApiError(
            'failed', object()
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 502, response.text)

    async def test_rate_limit_releases_the_key(self) -> None:
        self.slack.chat_postMessage.side_effect = [
            slack_errors.SlackApiError(
                'limited', {'ok': False, 'error': 'ratelimited'}
            ),
            {'ok': True, 'channel': 'C0123456789', 'ts': '1.2'},
        ]
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_ratelimited'}
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['ts'], '1.2')
        self.assertEqual(self.slack.chat_postMessage.await_count, 2)

    async def test_failed_later_part_keeps_the_key(self) -> None:
        """A failure after the first part was posted is a 502: a retry
        would post the first part again."""
        self.slack.chat_postMessage.side_effect = [
            {'ok': True, 'channel': 'C0123456789', 'ts': '1.1'},
            slack_errors.SlackApiError(
                'limited', {'ok': False, 'error': 'ratelimited'}
            ),
        ]
        paragraph = 'x' * 7000
        response = await self._post_to_channel(
            text=f'{paragraph}\n\n{paragraph}'
        )
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_unreachable'}
        )
        self.assertEqual(self.slack.chat_postMessage.await_count, 2)

    async def test_429_without_a_code_releases_the_key(self) -> None:
        response = mock.Mock(status_code=429)
        response.get.return_value = None
        self.slack.chat_postMessage.side_effect = slack_errors.SlackApiError(
            'limited', response
        )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_ratelimited'}
        )

    async def test_not_configured(self) -> None:
        self.token = ''
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_not_configured'}
        )
        self.slack.chat_postMessage.assert_not_awaited()

        # The key was not taken, so the step posts once a token is set.
        self.token = 'xoxb-test'
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_invalid_channel(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'post'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {'channel': '{{ trigger.channel }}', 'text': 'Hi'}
                    ),
                    self.run_id,
                ),
            )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'invalid_channel'}
        )
        self.slack.chat_postMessage.assert_not_awaited()

    async def _post_to_channel(
        self, key: str = 'post', **params: typing.Any
    ) -> httpx.Response:
        """Run the step with ``params``; ``key`` makes the idempotency key
        of another call."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'post'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {'channel': 'C0123456789', 'text': 'Hi', **params}
                    ),
                    self.run_id,
                ),
            )
        return await self.client.post(
            self.post_url,
            headers={'Idempotency-Key': f'{self.run_id}:{key}'},
        )

    async def test_thread_ts_posts_a_reply(self) -> None:
        response = await self._post_to_channel(thread_ts='1699999999.000200')
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='C0123456789',
            markdown_text=SENT + 'Hi',
            thread_ts='1699999999.000200',
        )

    async def test_null_thread_ts_posts_to_the_channel(self) -> None:
        response = await self._post_to_channel(thread_ts=None)
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='C0123456789',
            markdown_text=SENT + 'Hi',
            thread_ts=None,
        )

    async def test_invalid_thread_ts(self) -> None:
        response = await self._post_to_channel(
            thread_ts='{{ trigger.thread_ts }}'
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'invalid_thread_ts'}
        )
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_only_a_running_slack_step(self) -> None:
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/tell/slack',
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 409)
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/start/slack',
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 404)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'succeeded'"
                " WHERE run_id = %s AND node_id = 'post'",
                (self.run_id,),
            )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_only_the_engine(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        response = await self.client.post(
            self.post_url, headers={'Idempotency-Key': 'x'}
        )
        self.assertEqual(response.status_code, 403)
        self.slack.chat_postMessage.assert_not_awaited()

    def test_mark_done_response(self) -> None:
        self.assertEqual(
            workflow_runs._done_response(
                {
                    'action': 'step-slack',
                    'step_input': {'channel': 'C0123456789', 'text': 'x'},
                }
            ),
            {
                'channel': 'C0123456789',
                'ts': None,
                'permalink': None,
                'error': None,
            },
        )
        self.assertEqual(
            workflow_runs._done_response(
                {'action': 'step-slack', 'step_input': None}
            )['channel'],
            '',
        )
        self.assertEqual(
            workflow_runs._done_response(
                {'action': 'step-email', 'step_input': {}}
            ),
            {'recipients': [], 'failed': []},
        )

    async def _post_to_user(
        self, key: str = 'post', **params: typing.Any
    ) -> httpx.Response:
        """Run the step with ``user`` and ``params``; ``key`` makes the
        idempotency key of another call."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'post'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {'user': 'ada@example.com', 'text': 'Hi', **params}
                    ),
                    self.run_id,
                ),
            )
        config = mock.Mock(ui_url='https://imbi.example.com')
        with mock.patch.object(
            workflow_tickets.settings, 'get_server_config', return_value=config
        ):
            return await self.client.post(
                self.post_url,
                headers={'Idempotency-Key': f'{self.run_id}:{key}'},
            )

    def _slack_user(self, **user: typing.Any) -> None:
        self.slack.users_lookupByEmail = mock.AsyncMock(
            return_value={'ok': True, 'user': {'id': 'U1', **user}}
        )
        self.slack.conversations_open = mock.AsyncMock(
            return_value={'ok': True, 'channel': {'id': 'D0123456789'}}
        )
        self.slack.chat_postMessage.return_value = {
            'ok': True,
            'channel': 'D0123456789',
            'ts': '1700000000.000100',
        }

    async def _real_valkey(self) -> typing.Any:
        client = valkey_asyncio.Valkey.from_url(
            str(imbi_settings.Valkey().url)
        )
        self.addAsyncCleanup(client.aclose)
        patcher = mock.patch.object(
            workflow_runs.valkey, 'get_client', return_value=client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return client

    async def test_user_gets_a_direct_message(self) -> None:
        self._slack_user()
        response = await self._post_to_user()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['channel'], 'D0123456789')
        self.assertIsNone(response.json()['error'])
        self.slack.users_lookupByEmail.assert_awaited_once_with(
            email='ada@example.com'
        )
        self.slack.conversations_open.assert_awaited_once_with(users='U1')
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='D0123456789',
            markdown_text=self._linked() + 'Hi',
            thread_ts=None,
        )

    async def test_user_with_a_ticket_posts_in_its_thread(self) -> None:
        client = await self._real_valkey()
        self._slack_user()
        short_id = await self._make_task(self.org, 'Fix it')
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        key = f'{slack_threads.PREFIX}:{task["id"]}:ada@example.com'
        thread_key = f'{slack_threads.PREFIX}:dm:D0123456789:1700000000.000100'

        async def forget() -> None:
            await client.delete(key, thread_key)

        self.addAsyncCleanup(forget)
        response = await self._post_to_user(ticket=short_id)
        self.assertEqual(response.status_code, 200, response.text)
        # The first message starts the thread, with the ticket block.
        first = self.slack.chat_postMessage.await_args.kwargs
        self.assertIsNone(first['thread_ts'])
        self.assertIn(f'{short_id}: Fix it', first['markdown_text'])
        self.assertEqual(
            await slack_threads.get(
                client, str(task['id']), 'Ada@example.com'
            ),
            slack_threads.Thread('D0123456789', '1700000000.000100'),
        )
        self.assertEqual(
            await slack_threads.find(
                client, 'D0123456789', '1700000000.000100'
            ),
            slack_threads.TicketThread(
                str(task['id']), short_id, 'ada@example.com', self.org
            ),
        )
        # The next message of the ticket is a reply in that thread.
        response = await self._post_to_user('post:2', ticket=short_id)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.slack.chat_postMessage.await_args.kwargs,
            {
                'channel': 'D0123456789',
                'markdown_text': self._linked() + 'Hi',
                'thread_ts': '1700000000.000100',
            },
        )

    async def test_user_repeat_returns_the_first_result(self) -> None:
        """A repeat after a crash does not look the person up again: they
        can have left Slack since the message was sent."""
        self._slack_user()
        first = await self._post_to_user()
        self.assertEqual(first.status_code, 200, first.text)
        self.slack.users_lookupByEmail.side_effect = TimeoutError()
        again = await self._post_to_user()
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), first.json())
        self.slack.users_lookupByEmail.assert_awaited_once()
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_no_slack_user(self) -> None:
        self._slack_user()
        self.slack.users_lookupByEmail.side_effect = (
            slack_errors.SlackApiError(
                'users_not_found', {'ok': False, 'error': 'users_not_found'}
            )
        )
        response = await self._post_to_user()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'channel': '',
                'ts': None,
                'permalink': None,
                'error': 'no_slack_user',
            },
        )
        self.slack.chat_postMessage.assert_not_awaited()
        # A repeat takes the same port, also when the person joined
        # Slack since.
        self._slack_user()
        again = await self._post_to_user()
        self.assertEqual(again.json()['error'], 'no_slack_user')
        self.slack.users_lookupByEmail.assert_not_awaited()
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_bot_user_gets_no_message(self) -> None:
        for flags in ({'is_bot': True}, {'deleted': True}):
            self._slack_user(**flags)
            response = await self._post_to_user(f'post:{flags}')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['error'], 'no_slack_user')
            self.slack.conversations_open.assert_not_awaited()
            self.slack.chat_postMessage.assert_not_awaited()

    async def test_invalid_user(self) -> None:
        self._slack_user()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'post'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {'user': 'nobody@example', 'text': 'Hi'}
                    ),
                    self.run_id,
                ),
            )
        response = await self.client.post(self.post_url, headers=self.headers)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()['detail'], {'error': 'invalid_user'})
        self.slack.users_lookupByEmail.assert_not_awaited()

    async def test_failed_user_lookup_is_retried(self) -> None:
        self._slack_user()
        self.slack.users_lookupByEmail.side_effect = [
            TimeoutError(),
            {'ok': True, 'user': {'id': 'U1'}},
        ]
        response = await self._post_to_user()
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(
            response.json()['detail'],
            {'error': 'slack_lookup_failed', 'retry': True},
        )
        self.slack.chat_postMessage.assert_not_awaited()
        response = await self._post_to_user()
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_user_message_mentions_become_slack_mentions(self) -> None:
        self._slack_user()
        user_ids = {'ada@example.com': 'U1', 'bob@example.com': 'U2'}
        self.slack.users_lookupByEmail.side_effect = lambda email: {
            'ok': True,
            'user': {'id': user_ids[email]},
        }
        response = await self._post_to_user(text='Review <@bob@example.com>')
        self.assertEqual(response.status_code, 200, response.text)
        self.slack.conversations_open.assert_awaited_once_with(users='U1')
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='D0123456789',
            markdown_text=self._linked() + 'Review <@U2>',
            thread_ts=None,
        )

    def _mentioned(self, **users: typing.Any) -> None:
        """Look up each email of ``users``: a user, or the code of a Slack
        refusal. Any other email has no Slack user."""

        async def lookup(email: str) -> dict[str, typing.Any]:
            user = users.get(email, 'users_not_found')
            if isinstance(user, str):
                raise slack_errors.SlackApiError(
                    user, {'ok': False, 'error': user}
                )
            return {'ok': True, 'user': user}

        self.slack.users_lookupByEmail = mock.AsyncMock(side_effect=lookup)

    async def test_email_mentions_become_slack_mentions(self) -> None:
        self._mentioned(
            **{
                'ada@example.com': {'id': 'U1'},
                'bot@example.com': {'id': 'U2', 'is_bot': True},
                'gone@example.com': {'id': 'U3', 'deleted': True},
                'scope@example.com': 'missing_scope',
            }
        )
        response = await self._post_to_channel(
            text='<@ada@example.com> <@bot@example.com> <@gone@example.com>'
            ' <@scope@example.com> <@nobody@example.com> <@ada@example.com>'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.slack.users_lookupByEmail.await_count, 5)
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel='C0123456789',
            markdown_text=SENT
            + '<@U1> bot@example.com gone@example.com scope@example.com'
            ' nobody@example.com <@U1>',
            thread_ts=None,
        )

    async def test_mention_repeat_returns_the_first_result(self) -> None:
        self._mentioned(**{'ada@example.com': {'id': 'U1'}})
        first = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(first.status_code, 200, first.text)
        self.slack.users_lookupByEmail.side_effect = TimeoutError()
        again = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), first.json())
        self.slack.users_lookupByEmail.assert_awaited_once()
        self.slack.chat_postMessage.assert_awaited_once()

    async def test_mention_after_an_unknown_outcome(self) -> None:
        self._mentioned(**{'ada@example.com': {'id': 'U1'}})
        self.slack.chat_postMessage.side_effect = TimeoutError()
        response = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(response.status_code, 502, response.text)
        self.slack.users_lookupByEmail.side_effect = TimeoutError()
        response = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'outcome_unknown')
        self.slack.users_lookupByEmail.assert_awaited_once()

    async def test_failed_mention_lookup_is_retried(self) -> None:
        for error in (
            TimeoutError(),
            slack_errors.SlackApiError(
                'internal_error', {'ok': False, 'error': 'internal_error'}
            ),
        ):
            with self.subTest(error=error):
                self.slack.chat_postMessage.reset_mock()
                self.slack.users_lookupByEmail = mock.AsyncMock(
                    side_effect=[error, {'ok': True, 'user': {'id': 'U1'}}]
                )
                key = f'post:{type(error).__name__}'
                response = await self._post_to_channel(
                    key, text='<@ada@example.com>'
                )
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(
                    response.json()['detail'],
                    {'error': 'slack_lookup_failed', 'retry': True},
                )
                self.slack.chat_postMessage.assert_not_awaited()
                response = await self._post_to_channel(
                    key, text='<@ada@example.com>'
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.slack.chat_postMessage.assert_awaited_once_with(
                    channel='C0123456789',
                    markdown_text=SENT + '<@U1>',
                    thread_ts=None,
                )

    async def test_rate_limited_mention_lookup_is_retried(self) -> None:
        self.slack.users_lookupByEmail = mock.AsyncMock(
            side_effect=[
                slack_errors.SlackApiError(
                    'limited', {'ok': False, 'error': 'ratelimited'}
                ),
                {'ok': True, 'user': {'id': 'U1'}},
            ]
        )
        response = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'slack_ratelimited'}
        )
        self.slack.chat_postMessage.assert_not_awaited()
        response = await self._post_to_channel(text='<@ada@example.com>')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.slack.chat_postMessage.await_args.kwargs['markdown_text'],
            SENT + '<@U1>',
        )


class EngineAgentTaskTestCase(WorkflowRunTestCase):
    """The engine-only agent task routes of an agent step."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.admin = f'admin-{uuid.uuid4().hex[:8]}@example.com'
        self.agent = f'agent-{uuid.uuid4().hex[:8]}'
        self.plain = f'plain-{uuid.uuid4().hex[:8]}@example.com'
        self.starter = f'starter-{uuid.uuid4().hex[:8]}@example.com'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (u:User {{id: {admin}, email: {admin},
                             display_name: 'Admin', is_active: true,
                             is_admin: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'admin'}}]->(o)
            CREATE (s:User {{id: {starter}, email: {starter},
                             display_name: 'Starter', is_active: true,
                             is_admin: true}})
            CREATE (s)-[:MEMBER_OF {{role: 'admin'}}]->(o)
            CREATE (p:User {{id: {plain}, email: {plain},
                             display_name: 'Plain', is_active: true}})
            CREATE (p)-[:MEMBER_OF {{role: 'no-such-role'}}]->(o)
            CREATE (a:Agent {{id: {agent}, slug: {agent}, name: 'Fixer',
                              enabled: true, settings: '{{"task_budget": 5}}',
                              version: 1, org_id: {org}}})
            CREATE (a)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'admin': self.admin,
                'plain': self.plain,
                'starter': self.starter,
                'agent': self.agent,
            },
            ['id'],
        )
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.addAsyncCleanup(self._cleanup_tasks)
        await self._agent_run({'agent_id': self.agent, 'instruction': 'Go.'})
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        self.user_auth = overrides[permissions.get_current_user]
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        overrides[tickets._inject_store] = lambda: self.tasks

    async def _agent_run(
        self,
        pinned: dict[str, typing.Any],
        params: dict[str, typing.Any] | None = None,
        origin: dict[str, typing.Any] | None = None,
        *,
        for_each: bool = False,
    ) -> None:
        """Start a run of a workflow whose agent step has ``pinned``.

        ``params`` is the rendered input of the step; it defaults to
        ``pinned``. ``origin`` is added to the run's origin record.
        With ``for_each``, the agent step is the body of a for_each
        step, and its step is the one of item 0, ``ask.0``. Its node
        has the key ``ask_step``, so the item's key, ``ask_step.0``,
        differs from its id.
        """
        slug = f'agent-{uuid.uuid4().hex[:8]}'
        self.node_id = 'ask.0' if for_each else 'ask'
        self.node_key = 'ask_step.0' if for_each else 'ask'
        ask = _node('ask', 'agent', pinned)
        if for_each:
            ask['key'] = 'ask_step'
        nodes = [_node('start', 'manual'), ask]
        edges = [{'source': 'start', 'port': 0, 'target': 'ask'}]
        if for_each:
            nodes.append(_node('each', 'for_each', {'items': '{{ x.y }}'}))
            edges = [
                {'source': 'start', 'port': 0, 'target': 'each'},
                {'source': 'each', 'port': 0, 'target': 'ask'},
            ]
        await self.store.create(
            self.org,
            slug,
            workflows.Definition(
                name='Agent guard',
                description='',
                owner_team_id=self.team,
                graph={'nodes': nodes, 'edges': edges},
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.store.activate(self.org, slug, 1, self.admin, [])
        workflow = await self.store.get(self.org, slug)
        assert workflow is not None
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow['id'],
                version=1,
                trigger_node_id='start',
                origin_kind='human',
                origin_id=self.admin,
                origin={'kind': 'human', 'user': self.admin, **(origin or {})},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.admin,
            )
        )
        self.url = f'{self.base}/{slug}'
        self.run_id = str(run['id'])
        self.step_url = (
            f'{self.url}/runs/{self.run_id}/steps/{self.node_id}/agent-task'
        )
        await self._agent_step(params or pinned)

    async def _agent_step(
        self,
        params: dict[str, typing.Any],
        activated_by: str | None = None,
        origin_kind: str = 'human',
        origin_id: str | None = None,
        origin: dict[str, typing.Any] | None = None,
        payload: dict[str, typing.Any] | None = None,
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs'
                ' WHERE run_id = %s AND node_id = %s',
                (self.run_id, self.node_id),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input) VALUES (%s,'
                " %s, %s, 'agent', 'Ask', 'running', %s)",
                (
                    self.run_id,
                    self.node_id,
                    self.node_key,
                    workflows.runs.pg_json.Jsonb(params),
                ),
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET activated_by = %s,'
                ' origin_kind = %s, origin_id = %s,'
                ' origin = origin || %s, payload = payload || %s'
                ' WHERE id = %s',
                (
                    activated_by or self.admin,
                    origin_kind,
                    origin_id or self.admin,
                    workflows.runs.pg_json.Jsonb(origin or {}),
                    workflows.runs.pg_json.Jsonb(payload or {}),
                    self.run_id,
                ),
            )

    async def _cleanup_tasks(self) -> None:
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            OPTIONAL MATCH (n)-[:ACTS_AS]->(s:ServiceAccount)
            DETACH DELETE s, n
            RETURN 1 AS ok
            """,
            {'ids': [self.admin, self.plain, self.starter, self.agent]},
            ['ok'],
        )
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.ticket_projects'
                ' WHERE organization_id = %s',
                (self.org,),
            )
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

    async def _count(self) -> int:
        async with self.task_pool.connection() as conn:
            cur = await conn.execute(
                'SELECT COUNT(*) FROM tickets.tickets'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cur.fetchone()
        return row[0] if row else 0

    async def test_make_once_then_cancel(self) -> None:
        first = await self.client.post(self.step_url)
        self.assertEqual(first.status_code, 200, first.text)
        again = await self.client.post(self.step_url)
        self.assertEqual(again.json(), first.json())
        self.assertEqual(
            first.json(),
            {
                'task_id': first.json()['task_id'],
                'status': 'queued',
                'outcome': None,
                'reason': None,
                'summary': None,
                'result': None,
                # Set when the task is closed.
                **dict.fromkeys(agent_step.TicketAttributes.model_fields),
            },
        )
        self.assertEqual(await self._count(), 1)
        task = await self.tasks.get(self.org, first.json()['task_id'])
        assert task is not None
        self.assertEqual(task['owner'], self.admin)
        self.assertEqual(str(task['budget']), '5.000000')
        self.assertEqual(task['idempotency_key'], f'{self.run_id}:ask')
        self.assertEqual(
            task['origin'],
            {
                'kind': 'human',
                'user': self.admin,
                'workflow_run_id': self.run_id,
                'node_key': 'ask',
            },
        )
        for _ in range(2):
            response = await self.client.post(self.step_url + '/cancel')
            self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.post(self.step_url)
        self.assertEqual(
            (response.json()['status'], response.json()['outcome']),
            ('closed', 'cancelled_by_human'),
        )

    async def test_item_step_makes_its_own_task(self) -> None:
        """The step of an item of a for_each step has its node's agent,
        and its task the item's key."""
        await self._agent_run(
            {'agent_id': self.agent, 'instruction': 'Go.'}, for_each=True
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(task['idempotency_key'], f'{self.run_id}:ask_step.0')
        self.assertEqual(task['origin']['node_key'], 'ask_step.0')

    async def _child(self, parent: str, title: str) -> str:
        """Make an open agent child ticket of ``parent``."""
        found = await self.tasks.get(self.org, parent)
        assert found is not None
        task, _ = await self.tasks.create(
            tickets.NewTask(
                organization_id=self.org,
                agent_id=self.agent,
                agent_version=1,
                prompt_version=None,
                service_account_id='sa',
                title=title,
                description=title,
                origin_kind='ticket',
                origin_id=str(found['id']),
                origin={'kind': 'ticket'},
                idempotency_key=None,
                owner=self.admin,
                budget=None,
                chain_id=found['chain_id'],
            ),
            tickets.Actor('agent', self.agent, 'harness'),
            {},
        )
        return str(task['short_id'])

    async def test_cancel_cancels_the_descendants(self) -> None:
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        grandchild = await self._child(child, 'Plan')
        done = await self._child(root, 'Done')
        actor = tickets.Actor('agent', self.agent, 'harness')
        await self.tasks.set_outcome(
            self.org, done, 'done_acted', 'finished', actor
        )
        response = await self.client.post(self.step_url + '/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        for short_id in (root, child, grandchild):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(
                (task['status'], task['outcome']),
                ('closed', 'cancelled_by_human'),
                short_id,
            )
        # A ticket that closed before the cancel keeps its outcome.
        task = await self.tasks.get(self.org, done)
        assert task is not None
        self.assertEqual(task['outcome'], 'done_acted')

    async def test_cancel_skips_the_tickets_of_another_run(self) -> None:
        # Run A's step ticket is the parent of run B's step ticket
        # (parent_ticket). Run B owns its ticket and that ticket's
        # children: cancelling run A leaves them open.
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        root = response.json()['task_id']
        mine = await self._child(root, 'Writer')
        cancel_a = self.step_url + '/cancel'
        await self._agent_run(self._with_parent(root))
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        other = response.json()['task_id']
        theirs = await self._child(other, 'Their writer')
        response = await self.client.post(cancel_a)
        self.assertEqual(response.status_code, 204, response.text)
        for short_id, status in (
            (root, 'closed'),
            (mine, 'closed'),
            (other, 'queued'),
            (theirs, 'queued'),
        ):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(task['status'], status, short_id)
        task = await self.tasks.get(self.org, other)
        assert task is not None
        self.assertEqual(task['control'], 'run')

    async def test_reconcile_cancels_the_descendants(self) -> None:
        """The reconcile cancels the open children of an orphan task,
        as the cancel of the engine does (#1367)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        # Only the orphans of this test: other tests share the database.
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            row
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        ]
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, self.tasks), 2
        )
        for short_id in (root, child):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(task['control'], 'cancel', short_id)

    async def test_reconcile_finds_a_closed_task_with_open_children(
        self,
    ) -> None:
        """A task that closed while its child was open is still an
        orphan, but the task of a running step is not (#1367)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        await self.tasks.set_outcome(
            self.org,
            root,
            'cancelled_by_human',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )

        async def orphans() -> set[str]:
            return {
                row['short_id']
                for row in await self.runs.orphan_agent_tasks()
                if row['organization_id'] == self.org
            }

        self.assertEqual(await orphans(), set())
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        self.assertEqual(await orphans(), {root})
        await self.tasks.set_control(
            self.org, child, 'cancel', tickets.Actor('system', 'x', 'api')
        )
        self.assertEqual(await orphans(), set())

    async def test_reconcile_finds_a_task_above_a_running_same_run_step(
        self,
    ) -> None:
        """An open child that is the task of a running step of the same
        run does not hide its ended parent step task: the reconcile
        cancels the child (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                " node_key, node_type, title, status) VALUES (%s, 'ask2',"
                " 'ask2', 'agent', 'Ask 2', 'running')",
                (self.run_id,),
            )
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin = origin || %s,'
                ' idempotency_key = %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (
                    workflows.runs.pg_json.Jsonb(
                        {'workflow_run_id': self.run_id, 'node_key': 'ask2'}
                    ),
                    f'{self.run_id}:ask2',
                    self.org,
                    child,
                ),
            )
        await self.tasks.set_control(
            self.org, root, 'cancel', tickets.Actor('system', 'x', 'api')
        )
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            row
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        ]
        self.assertEqual(
            [row['short_id'] for row in store.orphan_agent_tasks.return_value],
            [root],
        )
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, self.tasks), 1
        )
        task = await self.tasks.get(self.org, child)
        assert task is not None
        self.assertEqual(task['control'], 'cancel')

    async def test_reconcile_skips_a_reopened_task_after_archive(
        self,
    ) -> None:
        """A step task that a person reopened is not the step's work,
        also after its log is archived and its ``reopened`` event is
        gone: the reconcile leaves its open child alone (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        actor = tickets.Actor('agent', self.agent, 'harness')
        await self.tasks.set_outcome(self.org, root, 'done_acted', None, actor)
        await self.tasks.reopen(
            self.org,
            root,
            'More to do.',
            tickets.Actor('human', self.admin, 'web'),
            tickets.HandOff('person', assignee=self.admin),
        )
        child = await self._child(root, 'Writer')
        await self.tasks.set_outcome(self.org, root, 'done_acted', None, actor)
        found = await self.tasks.get(self.org, root)
        assert found is not None
        self.assertTrue(
            await self.tasks.archive(found['id'], found['last_seq'])
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            row
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        ]
        self.assertEqual(store.orphan_agent_tasks.return_value, [])
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, self.tasks), 0
        )
        task = await self.tasks.get(self.org, child)
        assert task is not None
        self.assertEqual(task['control'], 'run')

    async def test_reconcile_skips_a_reopened_descendant(self) -> None:
        """The reconcile cancels an orphan task and its open children,
        but not a descendant step task that a person reopened, nor the
        open work below it (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        mine = await self._child(root, 'Writer')
        reopened = await self._child(root, 'Ask 2')
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin = origin || %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (
                    workflows.runs.pg_json.Jsonb(
                        {'workflow_run_id': self.run_id, 'node_key': 'ask2'}
                    ),
                    self.org,
                    reopened,
                ),
            )
        actor = tickets.Actor('agent', self.agent, 'harness')
        await self.tasks.set_outcome(
            self.org, reopened, 'done_acted', None, actor
        )
        await self.tasks.reopen(
            self.org,
            reopened,
            'More to do.',
            tickets.Actor('human', self.admin, 'web'),
            tickets.HandOff('person', assignee=self.admin),
        )
        theirs = await self._child(reopened, 'Person writer')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            row
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        ]
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, self.tasks), 2
        )
        for short_id, control in (
            (root, 'cancel'),
            (mine, 'cancel'),
            (reopened, 'run'),
            (theirs, 'run'),
        ):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(task['control'], control, short_id)

    async def test_reconcile_skips_a_task_reopened_after_the_query(
        self,
    ) -> None:
        """A person reopens an orphan step task after the reconcile read
        it: the reconcile cancels nothing in its tree (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            row
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        ]
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET period_started_at = now()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, root),
            )
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, self.tasks), 0
        )
        for short_id in (root, child):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(task['control'], 'run', short_id)

    async def test_orphan_walk_stops_at_a_reopened_ordinary_ticket(
        self,
    ) -> None:
        """An ended step with a reopened ordinary child and an open
        agent grandchild is not an orphan: the cancel walk stops at the
        child, so the sweep would find the step again each pass (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET period_started_at = now()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, child),
            )
        await self._child(child, 'Plan')
        await self.tasks.set_outcome(
            self.org,
            root,
            'done_acted',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'ask'",
                (self.run_id,),
            )
        self.assertEqual(
            [
                row
                for row in await self.runs.orphan_agent_tasks()
                if row['organization_id'] == self.org
            ],
            [],
        )

    async def test_cancel_of_a_closed_task_cancels_its_children(
        self,
    ) -> None:
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        child = await self._child(root, 'Writer')
        await self.tasks.set_outcome(
            self.org,
            root,
            'cancelled_by_human',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url + '/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        task = await self.tasks.get(self.org, child)
        assert task is not None
        self.assertEqual(task['outcome'], 'cancelled_by_human')

    async def test_cancel_reaches_a_child_made_during_the_walk(
        self,
    ) -> None:
        """A child that the agent makes after the walk read the tree,
        before its parent got the cancel, is cancelled by the next walk."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        made: list[str] = []
        read = self.tasks._uncancelled_tree

        async def read_then_make(
            task: dict[str, typing.Any], *args: typing.Any
        ) -> list[str]:
            found = await read(task, *args)
            if not made:
                made.append(await self._child(root, 'Late'))
            return found

        with mock.patch.object(
            self.tasks, '_uncancelled_tree', side_effect=read_then_make
        ):
            cancelled = await self.tasks.cancel_tree(
                await self.tasks.get(self.org, root),
                tickets.Actor('human', 'ops@example.com', 'web'),
            )
        self.assertEqual(cancelled, [root, made[0]])
        task = await self.tasks.get(self.org, made[0])
        assert task is not None
        self.assertEqual(task['outcome'], 'cancelled_by_human')

    async def test_cancel_cancels_a_reopened_descendant(self) -> None:
        """The cancel of a step walks the full subtree: a descendant
        that a person reopened, and its child, get the cancel too. Only
        the reconcile skips them (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        reopened = await self._child(root, 'Plan')
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET period_started_at = now()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, reopened),
            )
        theirs = await self._child(reopened, 'Person writer')
        response = await self.client.post(self.step_url + '/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        for short_id in (root, reopened, theirs):
            task = await self.tasks.get(self.org, short_id)
            assert task is not None
            self.assertEqual(task['control'], 'cancel', short_id)

    async def test_parent_with_a_cancel_makes_no_child(self) -> None:
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET control = 'cancel'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, root),
            )
        with self.assertRaises(tickets.TaskClosed):
            await self._child(root, 'Writer')

    async def test_cancel_skips_a_child_handed_to_a_person(self) -> None:
        """A child that goes to a person after the walk read the tree
        is skipped, and the walk goes on."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        handed = await self._child(root, 'Writer')
        later = await self._child(root, 'Plan')
        with mock.patch.object(
            self.tasks, 'set_control', side_effect=self._hand_off_first(handed)
        ):
            cancelled = await self.tasks.cancel_tree(
                await self.tasks.get(self.org, root),
                tickets.Actor('human', 'ops@example.com', 'web'),
            )
        self.assertIn(later, cancelled)
        self.assertNotIn(handed, cancelled)

    async def test_reconcile_skips_the_subtree_of_a_late_hand_off(
        self,
    ) -> None:
        """A child that goes to a person after the reconcile walk read
        the tree: the next walk reads the tree again, so the child's
        open work is not cancelled (#1372)."""
        response = await self.client.post(self.step_url)
        root = response.json()['task_id']
        handed = await self._child(root, 'Writer')
        below = await self._child(handed, 'Plan')
        with mock.patch.object(
            self.tasks, 'set_control', side_effect=self._hand_off_first(handed)
        ):
            cancelled = await self.tasks.cancel_tree(
                await self.tasks.get(self.org, root),
                tickets.Actor('system', 'reconcile', 'api'),
                skip_reopened=True,
            )
        self.assertEqual(cancelled, [root])
        task = await self.tasks.get(self.org, below)
        assert task is not None
        self.assertEqual(task['control'], 'run')

    def _hand_off_first(
        self, handed: str
    ) -> collections.abc.Callable[
        ..., collections.abc.Awaitable[dict[str, typing.Any]]
    ]:
        """Return a ``set_control`` that first gives ``handed`` to a
        person, as a person does between the walk's read and write."""
        set_control = self.tasks.set_control

        async def hand_off_then_set(
            org: str, short_id: str, *args: typing.Any
        ) -> dict[str, typing.Any]:
            if short_id == handed:
                await self.tasks.hand_off(
                    org,
                    short_id,
                    tickets.HandOff('person', assignee=self.admin),
                    tickets.Actor('human', self.admin, 'web'),
                )
            return await set_control(org, short_id, *args)

        return hand_off_then_set

    async def test_summary_keeps_an_empty_text_turn(self) -> None:
        response = await self.client.post(self.step_url)
        short_id = response.json()['task_id']
        actor = tickets.Actor('agent', self.agent, 'harness')
        await self.tasks.append_events(
            self.org,
            short_id,
            [
                tickets.NewEvent(
                    event_id=uuid.uuid4(),
                    type='turn',
                    payload={'kind': 'text', 'body': ''},
                    actor=actor,
                )
            ],
            None,
        )
        await self.tasks.set_outcome(
            self.org, short_id, 'done_acted', 'finished', actor
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.json()['summary'], '')

    async def _turns(self, short_id: str, *kinds: str) -> None:
        actor = tickets.Actor('agent', self.agent, 'harness')
        await self.tasks.append_events(
            self.org,
            short_id,
            [
                tickets.NewEvent(
                    event_id=uuid.uuid4(),
                    type='turn',
                    payload={'kind': kind, 'body': f'A {kind} turn.'},
                    actor=actor,
                )
                for kind in kinds
            ],
            None,
        )

    async def test_summary_is_never_thinking(self) -> None:
        response = await self.client.post(self.step_url)
        short_id = response.json()['task_id']
        await self._turns(short_id, 'text', 'thinking', 'warning')
        await self.tasks.set_outcome(
            self.org,
            short_id,
            'done_acted',
            'finished',
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.json()['summary'], 'A text turn.')

    async def test_summary_without_a_text_turn_is_the_reason(self) -> None:
        response = await self.client.post(self.step_url)
        short_id = response.json()['task_id']
        await self._turns(short_id, 'thinking')
        await self.tasks.set_outcome(
            self.org,
            short_id,
            'failed_external',
            'jira_down',
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.json()['summary'], 'jira_down')

    async def test_summary_without_a_text_turn_or_reason_is_empty(
        self,
    ) -> None:
        response = await self.client.post(self.step_url)
        short_id = response.json()['task_id']
        await self._turns(short_id, 'thinking')
        await self.tasks.set_outcome(
            self.org,
            short_id,
            'done_acted',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.json()['summary'], '')

    async def test_output_fields_make_the_schema(self) -> None:
        await self._agent_step(
            {
                'agent_id': self.agent,
                'instruction': 'Go.',
                'output_fields': [{'name': 'n', 'type': 'integer'}],
            }
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task_id = response.json()['task_id']
        task = await self.tasks.get(self.org, task_id)
        assert task is not None
        self.assertEqual(
            task['output_schema'],
            {
                'type': 'object',
                'properties': {'n': {'type': 'integer'}},
                'required': ['n'],
                'additionalProperties': False,
            },
        )
        await self.tasks.set_outcome(
            self.org,
            task_id,
            'done_acted',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
            {'n': 3},
        )
        config = mock.Mock(ui_url='https://imbi.example.com')
        with mock.patch.object(
            workflow_tickets.settings, 'get_server_config', return_value=config
        ):
            response = await self.client.post(self.step_url)
        self.assertEqual(response.json()['result'], {'n': 3})
        self.assertEqual(
            {
                k: response.json()[k]
                for k in agent_step.TicketAttributes.model_fields
            },
            {
                'title': 'Agent guard: Ask',
                'url': 'https://imbi.example.com/tickets/'
                f'{self.org}/{task_id}',
                'project': None,
                'agent': self.agent,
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

    async def _step_task(
        self, params: dict[str, typing.Any], **step: typing.Any
    ) -> dict[str, typing.Any]:
        await self._agent_step(params, **step)
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        return task

    async def _task_title(self, params: dict[str, typing.Any]) -> str:
        task = await self._step_task(
            {'agent_id': self.agent, 'instruction': 'Go.', **params}
        )
        return str(task['title'])

    async def test_task_title_defaults_to_the_step(self) -> None:
        self.assertEqual(await self._task_title({}), 'Agent guard: Ask')

    async def test_task_title_from_the_step_input(self) -> None:
        # The engine renders task_title like the instruction.
        self.assertEqual(
            await self._task_title({'task_title': 'ENG-1: implement'}),
            'ENG-1: implement',
        )

    async def test_malformed_input_is_422(self) -> None:
        # Not a 500: the engine would retry it, and it fails each time.
        for params in ({'agent_id': self.agent}, {'budget': 'x'}):
            await self._agent_step(params)
            response = await self.client.post(self.step_url)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(
                response.json()['detail'], {'error': 'invalid_params'}
            )
        self.assertEqual(await self._count(), 0)

    async def test_budget_above_the_agent_is_422(self) -> None:
        await self._agent_step(
            {'agent_id': self.agent, 'instruction': 'Go.', 'budget': 6}
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self._count(), 0)

    async def test_refusals(self) -> None:
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/start/agent-task'
        )
        self.assertEqual(response.status_code, 404)
        await self._agent_run({'agent_id': 'nope', 'instruction': 'Go.'})
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()['detail'], {'error': 'agent_not_found'}
        )
        # The person who started the run and the activator are members
        # with no ticket:create.
        await self._agent_run({'agent_id': self.agent, 'instruction': 'Go.'})
        await self._agent_step(
            {'agent_id': self.agent, 'instruction': 'Go.'},
            activated_by=self.plain,
            origin={'user': self.plain},
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()['detail'], {'error': 'owner_forbidden'}
        )
        # A scheduled run: the activator is a member with no
        # ticket:create.
        await self._agent_step(
            {'agent_id': self.agent, 'instruction': 'Go.'},
            activated_by=self.plain,
            origin_kind='schedule',
            origin_id='nightly',
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._count(), 0)

    async def test_owner_of_the_task(self) -> None:
        params = {'agent_id': self.agent, 'instruction': 'Go.'}
        hook = {'origin_kind': 'webhook', 'origin_id': 'hook'}
        # The activator is admin; each case names the expected owner.
        cases: dict[str, tuple[dict[str, typing.Any], str]] = {
            'starter': ({'origin': {'user': self.starter}}, self.starter),
            'starter with no ticket:create': (
                {'origin': {'user': self.plain}},
                self.admin,
            ),
            'scheduled run': (
                {
                    'origin_kind': 'schedule',
                    'origin_id': 'nightly',
                    'origin': {'user': None},
                },
                self.admin,
            ),
            'webhook actor': (
                {**hook, 'origin': {'user': self.starter}},
                self.starter,
            ),
            'actor with no ticket:create': (
                {**hook, 'origin': {'user': self.plain}},
                self.admin,
            ),
        }
        for name, (step, owner) in cases.items():
            with self.subTest(name):
                await self._agent_run(params)
                task = await self._step_task(params, **step)
                self.assertEqual(task['owner'], owner)

    async def test_agent_owns_the_task_instead_of_the_activator(
        self,
    ) -> None:
        account = await self.agent_account(self.agent)
        params = {'agent_id': self.agent, 'instruction': 'Go.'}
        schedule = {
            'origin_kind': 'schedule',
            'origin_id': 'nightly',
            'origin': {'user': None},
        }
        hook = {'origin_kind': 'webhook', 'origin_id': 'hook'}
        theirs = await self._parent(owner=account)
        cases: dict[str, tuple[dict[str, typing.Any], str]] = {
            'scheduled run': (schedule, account),
            'webhook with no person': (
                {**hook, 'origin': {'user': None}},
                account,
            ),
            'actor with no ticket:create': (
                {**hook, 'origin': {'user': self.plain}},
                account,
            ),
            'a ticket of an agent started the run': (
                self._ticket_run('ticket_fields_changed', theirs),
                account,
            ),
            'actor': (
                {**hook, 'origin': {'user': self.starter}},
                self.starter,
            ),
            # The activator started the run by hand: it is their run.
            'activator': ({'origin': {'user': self.admin}}, self.admin),
        }
        for name, (step, owner) in cases.items():
            with self.subTest(name):
                await self._agent_run(params)
                task = await self._step_task(params, **step)
                self.assertEqual(task['owner'], owner)
        with self.subTest('the account is not active'):
            await self.graph.execute(
                'MATCH (s:ServiceAccount {{slug: {slug}}})'
                ' SET s.is_active = false RETURN s.id AS id',
                {'slug': account},
                ['id'],
            )
            await self._agent_run(params)
            task = await self._step_task(params, **schedule)
            self.assertEqual(task['owner'], self.admin)

    async def test_activator_without_ticket_create_stops_the_step(
        self,
    ) -> None:
        # The person of the origin can make tasks; the activator cannot.
        for kind in ('human', 'webhook'):
            with self.subTest(kind):
                await self._agent_run(
                    {'agent_id': self.agent, 'instruction': 'Go.'}
                )
                await self._agent_step(
                    {'agent_id': self.agent, 'instruction': 'Go.'},
                    activated_by=self.plain,
                    origin_kind=kind,
                    origin={'user': self.starter},
                )
                response = await self.client.post(self.step_url)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._count(), 0)

    async def test_only_the_engine(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        for path in ('', '/cancel'):
            response = await self.client.post(self.step_url + path)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._count(), 0)

    async def test_ids_come_from_the_pinned_version(self) -> None:
        # Run input renders a template to a literal id; it is refused.
        await self._agent_run(
            {'agent_id': '{{ trigger.agent }}', 'instruction': 'Go.'},
            {'agent_id': self.agent, 'instruction': 'Go.'},
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()['detail'], {'error': 'agent_params_not_literal'}
        )
        # Rendered input that names another agent does not change it.
        await self._agent_run(
            {'agent_id': self.agent, 'instruction': 'Go.'},
            {'agent_id': 'other', 'instruction': 'Go.'},
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(task['agent_id'], self.agent)

    async def test_trigger_project_comes_from_the_run_origin(self) -> None:
        pinned = {
            'agent_id': self.agent,
            'instruction': 'Go.',
            'project_id': agent_step.TRIGGER_PROJECT,
        }
        await self._agent_run(pinned)
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'trigger_project_missing'}
        )
        # The origin's project is used: this one is not in the org.
        await self._agent_run(pinned, origin={'project_id': 'p-missing'})
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('p-missing', response.text)
        self.assertEqual(await self._count(), 0)
        # A valid origin project wins over a rendered project_id.
        await self._agent_run(
            pinned,
            {**pinned, 'project_id': 'p-other'},
            origin={'project_id': self.project},
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(
            [p['project_id'] for p in task['projects']], [self.project]
        )

    async def test_referenced_project_comes_from_the_step_input(
        self,
    ) -> None:
        pinned = {
            'agent_id': self.agent,
            'instruction': 'Go.',
            'project_id': '{{ review.result.project }}',
        }
        # The engine did not render it, or it rendered to nothing.
        for rendered in (pinned, {**pinned, 'project_id': ' '}):
            await self._agent_run(pinned, rendered)
            response = await self.client.post(self.step_url)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(
                response.json()['detail'], {'error': 'project_not_rendered'}
            )
        self.assertEqual(await self._count(), 0)
        # It rendered to a project that is not in the org.
        await self._agent_run(pinned, {**pinned, 'project_id': 'p-missing'})
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('p-missing', response.text)
        self.assertEqual(await self._count(), 0)
        await self._agent_run(pinned, {**pinned, 'project_id': self.project})
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(
            [p['project_id'] for p in task['projects']], [self.project]
        )

    async def test_literal_project_ignores_the_step_input(self) -> None:
        pinned = {
            'agent_id': self.agent,
            'instruction': 'Go.',
            'project_id': self.project,
        }
        await self._agent_run(pinned, {**pinned, 'project_id': 'p-other'})
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(
            [p['project_id'] for p in task['projects']], [self.project]
        )

    async def _parent(
        self, org: str | None = None, owner: str | None = None
    ) -> dict[str, typing.Any]:
        """Make a ticket that is not a task of a run."""
        task, _ = await self.tasks.create(
            tickets.NewTask(
                organization_id=org or self.org,
                agent_id=self.agent,
                agent_version=1,
                prompt_version=None,
                service_account_id='sa',
                title='Deliver it',
                description='Deliver it',
                origin_kind='human',
                origin_id=self.admin,
                origin={'kind': 'human', 'user': self.admin},
                idempotency_key=None,
                owner=owner or self.admin,
                budget=None,
            ),
            tickets.Actor('human', self.admin, 'web'),
            {},
        )
        return task

    def _with_parent(self, parent: str) -> dict[str, typing.Any]:
        return {
            'agent_id': self.agent,
            'instruction': 'Go.',
            'parent_ticket': parent,
        }

    async def test_parent_ticket_makes_a_child_of_the_run(self) -> None:
        parent = await self._parent()
        pinned = self._with_parent(parent['short_id'])
        await self._agent_run(pinned)
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        child = await self.tasks.get(self.org, response.json()['task_id'])
        assert child is not None
        self.assertEqual(child['parent_id'], parent['id'])
        # The origin, key, and chain stay those of a task of the run.
        self.assertEqual(child['origin']['workflow_run_id'], self.run_id)
        self.assertEqual(child['origin']['node_key'], 'ask')
        self.assertEqual(child['idempotency_key'], f'{self.run_id}:ask')
        self.assertEqual(child['chain_id'], child['id'])
        # Related tickets of both.
        related = await self.tasks.relations(parent)
        self.assertEqual(
            [c['short_id'] for c in related['children']],
            [child['short_id']],
        )
        related = await self.tasks.relations(child)
        assert related['parent'] is not None
        self.assertEqual(related['parent']['short_id'], parent['short_id'])
        # The history of both.
        created = (await self.tasks.events(child['id'], 0, 10))[0]
        self.assertEqual(created['type'], 'ticket.created')
        self.assertEqual(created['payload']['parent'], parent['short_id'])
        events = await self.tasks.events(parent['id'], 0, 10)
        self.assertEqual(
            [(e['type'], e['payload']) for e in events[1:]],
            [
                (
                    'child.created',
                    {'child': child['short_id'], 'title': 'Agent guard: Ask'},
                )
            ],
        )
        # A repeat returns the task and writes no event.
        again = await self.client.post(self.step_url)
        self.assertEqual(again.json()['task_id'], child['short_id'])
        self.assertEqual(len(await self.tasks.events(parent['id'], 0, 10)), 2)
        # The run still gets the outcome of the task.
        await self.tasks.set_outcome(
            self.org,
            child['short_id'],
            'done_acted',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(
            (response.json()['status'], response.json()['outcome']),
            ('closed', 'done_acted'),
        )
        # The parent is still open: a run does not close it.
        found = await self.tasks.get(self.org, parent['short_id'])
        assert found is not None
        self.assertNotEqual(found['status'], 'closed')

    def _comment(
        self, parent: dict[str, typing.Any], author: str
    ) -> dict[str, typing.Any]:
        """Return the run fields of a comment by ``author`` on
        ``parent``."""
        return {
            'origin_kind': 'ticket_commented',
            'origin_id': str(parent['id']),
            'origin': {'task_id': parent['short_id']},
            'payload': {'author': author},
        }

    def _ticket_run(
        self,
        kind: str,
        ticket: dict[str, typing.Any],
        **origin: typing.Any,
    ) -> dict[str, typing.Any]:
        """Return the run fields of a ``kind`` trigger of ``ticket``:
        a ticket trigger records no person in the origin."""
        return {
            'origin_kind': kind,
            'origin_id': str(ticket['id']),
            'origin': {'user': None, 'task_id': ticket['short_id'], **origin},
        }

    async def test_owner_of_the_triggering_ticket_owns_the_task(
        self,
    ) -> None:
        # A workflow, an agent, or the owner's own comment on the ticket
        # started the run: the ticket's owner owns the task of every
        # agent step, so the agent's requests and hand-offs reach them.
        ticket = await self._parent(owner=self.starter)
        params = {'agent_id': self.agent, 'instruction': 'Go.'}
        hook = {'origin_kind': 'webhook', 'origin_id': 'hook'}
        cases: dict[str, tuple[dict[str, typing.Any], str]] = {
            'the owner commented': (
                # The author is compared without case.
                self._comment(ticket, self.starter.upper()),
                self.starter,
            ),
            'a workflow changed a custom field': (
                self._ticket_run('ticket_fields_changed', ticket),
                self.starter,
            ),
            'a workflow changed the labels': (
                self._ticket_run('ticket_labels_changed', ticket),
                self.starter,
            ),
            'an agent changed the state': (
                self._ticket_run('ticket_state_changed', ticket),
                self.starter,
            ),
            'a person changed a custom field': (
                # The change does not record which person made it.
                self._ticket_run(
                    'ticket_fields_changed', ticket, by_person=True
                ),
                self.admin,
            ),
            'a person changed the state': (
                self._ticket_run(
                    'ticket_state_changed', ticket, by_person=True
                ),
                self.admin,
            ),
            'a webhook run with a task id': (
                {**hook, 'origin': {'task_id': ticket['short_id']}},
                self.admin,
            ),
            'a scheduled run with a task id': (
                {
                    'origin_kind': 'schedule',
                    'origin_id': 'nightly',
                    'origin': {'user': None, 'task_id': ticket['short_id']},
                },
                self.admin,
            ),
            'a ticket trigger with no ticket': (
                {
                    'origin_kind': 'ticket_fields_changed',
                    'origin_id': str(ticket['id']),
                    'origin': {'user': None},
                },
                self.admin,
            ),
        }
        for name, (step, owner) in cases.items():
            for pinned in (params, self._with_parent(ticket['short_id'])):
                with self.subTest(name, parent='parent_ticket' in pinned):
                    await self._agent_run(pinned)
                    task = await self._step_task(pinned, **step)
                    self.assertEqual(task['owner'], owner)

    async def test_ticket_owner_owns_the_ticket_of_a_create_step(
        self,
    ) -> None:
        # A create_ticket step's ticket has the agent step owner too.
        ticket = await self._parent(owner=self.starter)
        await self._agent_run({'agent_id': self.agent, 'instruction': 'Go.'})
        await self._agent_step(
            {'title': 'Follow up', 'description': 'Check it.'},
            **self._ticket_run('ticket_fields_changed', ticket),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs'
                " SET node_type = 'create_ticket'"
                ' WHERE run_id = %s AND node_id = %s',
                (self.run_id, self.node_id),
            )
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/{self.node_id}/create-ticket'
        )
        self.assertEqual(response.status_code, 200, response.text)
        made = await self.tasks.get(self.org, response.json()['task_id'])
        assert made is not None
        self.assertEqual(made['owner'], self.starter)

    async def test_comment_by_another_person_keeps_the_origin_rule(
        self,
    ) -> None:
        # Another person's comment on the owner's ticket does not give
        # the owner the task.
        parent = await self._parent(owner=self.starter)
        pinned = self._with_parent(parent['short_id'])
        await self._agent_run(pinned)
        task = await self._step_task(
            pinned, **self._comment(parent, self.plain)
        )
        self.assertEqual(task['owner'], self.admin)

    async def test_parent_owner_without_ticket_create_falls_back(
        self,
    ) -> None:
        parent = await self._parent(owner=self.plain)
        pinned = self._with_parent(parent['short_id'])
        await self._agent_run(pinned)
        task = await self._step_task(
            pinned, **self._comment(parent, self.plain)
        )
        self.assertEqual(task['owner'], self.admin)

    async def test_referenced_parent_ticket_comes_from_the_step_input(
        self,
    ) -> None:
        parent = await self._parent()
        other = await self._parent()
        pinned = self._with_parent('{{ trigger.task_id }}')
        # The engine did not render it, or it rendered to another value.
        for rendered in (pinned['parent_ticket'], 'T-'):
            await self._agent_run(
                pinned, {**pinned, 'parent_ticket': rendered}
            )
            response = await self.client.post(self.step_url)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(
                response.json()['detail'],
                {'error': 'parent_ticket_not_rendered'},
            )
        self.assertEqual(await self._count(), 2)
        await self._agent_run(
            pinned, {**pinned, 'parent_ticket': parent['short_id']}
        )
        task = await self._step_task(
            {**pinned, 'parent_ticket': parent['short_id']}
        )
        self.assertEqual(task['parent_id'], parent['id'])
        # A literal parent ignores the step input.
        await self._agent_run(
            self._with_parent(other['short_id']),
            self._with_parent(parent['short_id']),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(task['parent_id'], other['id'])

    async def test_parent_ticket_that_renders_to_nothing_is_no_parent(
        self,
    ) -> None:
        pinned = self._with_parent('{{ trigger.task_id }}')
        for rendered in ('', None):
            with self.subTest(rendered=rendered):
                await self._agent_run(
                    pinned, {**pinned, 'parent_ticket': rendered}
                )
                response = await self.client.post(self.step_url)
                self.assertEqual(response.status_code, 200, response.text)
                task = await self.tasks.get(
                    self.org, response.json()['task_id']
                )
                assert task is not None
                self.assertIsNone(task['parent_id'])

    async def test_parent_ticket_refusals(self) -> None:
        # A ticket of another organization: this one has no tickets.
        other_org = f'other-{uuid.uuid4().hex[:8]}'
        self.addAsyncCleanup(self._cleanup_org_tickets, other_org)
        foreign = await self._parent(other_org)
        for short_id in (foreign['short_id'], 'T-999'):
            with self.subTest(short_id):
                await self._agent_run(self._with_parent(short_id))
                response = await self.client.post(self.step_url)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()['detail'],
                    {'error': 'parent_ticket_not_found'},
                )
        self.assertEqual(await self._count(), 0)
        foreign_row = await self.tasks.get(other_org, foreign['short_id'])
        assert foreign_row is not None
        self.assertEqual(
            len(await self.tasks.events(foreign_row['id'], 0, 10)), 1
        )
        # The activator cannot read tickets.
        parent = await self._parent()
        await self._agent_run(self._with_parent(parent['short_id']))
        with mock.patch.object(
            workflow_runs.tickets, 'may_read', return_value=False
        ) as may_read:
            response = await self.client.post(self.step_url)
        may_read.assert_awaited_once_with(mock.ANY, mock.ANY, self.admin)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'parent_ticket_forbidden'}
        )
        self.assertEqual(await self._count(), 1)
        may_read = workflow_runs.tickets.may_read
        self.assertTrue(await may_read(self.graph, self.org, self.admin))
        self.assertFalse(await may_read(self.graph, self.org, self.plain))
        # A child origin takes its parent from the origin, not both.
        with self.assertRaises(ValueError):
            await self.tasks.create(
                tickets.NewTask(
                    organization_id=self.org,
                    agent_id=self.agent,
                    agent_version=1,
                    prompt_version=None,
                    service_account_id='sa',
                    title='Child',
                    description='Child',
                    origin_kind='task',
                    origin_id=str(parent['id']),
                    origin={},
                    idempotency_key=None,
                    owner=self.admin,
                    budget=None,
                    parent=parent['short_id'],
                ),
                tickets.Actor('human', self.admin, 'web'),
                {},
            )

    async def test_closed_parent_or_one_with_a_cancel_takes_the_child(
        self,
    ) -> None:
        closed = await self._parent()
        await self.tasks.set_outcome(
            self.org,
            closed['short_id'],
            'cancelled_by_human',
            None,
            tickets.Actor('agent', self.agent, 'harness'),
        )
        found = await self.tasks.get(self.org, closed['short_id'])
        assert found is not None
        self.assertEqual(found['status'], 'closed')
        cancelling = await self._parent()
        async with self.task_pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET control = 'cancel' WHERE id = %s",
                (cancelling['id'],),
            )
        for parent in (closed, cancelling):
            with self.subTest(parent['short_id']):
                await self._agent_run(self._with_parent(parent['short_id']))
                response = await self.client.post(self.step_url)
                self.assertEqual(response.status_code, 200, response.text)
                child = await self.tasks.get(
                    self.org, response.json()['task_id']
                )
                assert child is not None
                self.assertEqual(child['parent_id'], parent['id'])
                self.assertEqual(child['status'], 'queued')
                self.assertEqual(child['control'], 'run')

    async def _cleanup_org_tickets(self, org: str) -> None:
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.tickets WHERE organization_id = %s',
                (org,),
            )
            await conn.execute(
                'DELETE FROM tickets.ticket_id_sequences'
                ' WHERE organization_id = %s',
                (org,),
            )

    async def _plant(self, origin: dict[str, typing.Any], agent: str) -> str:
        """Make a task with the step's origin and key, not by the step."""
        task, _ = await self.tasks.create(
            tickets.NewTask(
                organization_id=self.org,
                agent_id=agent,
                agent_version=1,
                prompt_version=None,
                service_account_id='sa',
                title='Planted',
                description='Planted',
                origin_kind='human',
                origin_id=self.admin,
                origin=origin,
                idempotency_key=f'{self.run_id}:ask',
                owner=self.email,
                budget=None,
            ),
            tickets.Actor('human', self.email, 'web'),
            {},
        )
        return task['short_id']

    async def test_task_with_the_key_not_made_by_the_step(self) -> None:
        short_id = await self._plant(
            {'kind': 'human', 'user': self.admin}, self.agent
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail'], {'error': 'task_key_conflict'}
        )
        response = await self.client.post(self.step_url + '/cancel')
        self.assertEqual(response.status_code, 204)
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        self.assertEqual(task['control'], 'run')

    async def test_task_with_another_agent(self) -> None:
        await self._plant(
            {
                'kind': 'human',
                'user': self.admin,
                'workflow_run_id': self.run_id,
                'node_key': 'ask',
            },
            'other-agent',
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail'], {'error': 'task_key_conflict'}
        )

    async def test_task_handed_off_to_a_person(self) -> None:
        """The agent hands the step's task to a person, which clears its
        agent: the step keeps the task, pending until the person closes
        it."""
        response = await self.client.post(self.step_url)
        short_id = response.json()['task_id']
        await self.tasks.hand_off(
            self.org,
            short_id,
            tickets.HandOff('person', assignee=self.admin),
            tickets.Actor('agent', self.agent, 'harness'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['task_id'], short_id)
        self.assertEqual(body['status'], 'open')
        await self.tasks.set_outcome(
            self.org,
            short_id,
            'done_acted',
            'Merged.',
            tickets.Actor('human', self.admin, 'web'),
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'closed')
        self.assertEqual(body['outcome'], 'done_acted')

    async def test_run_detail_hides_task_content(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed',"
                ' port = 1, output = %s'
                " WHERE run_id = %s AND node_id = 'ask'",
                (
                    workflows.runs.pg_json.Jsonb(
                        {
                            'task_id': 'T-1',
                            'outcome': 'failed_external',
                            'reason': 'secret_reason',
                            'summary': 'Secret summary.',
                            'result': {'secret': True},
                            'title': 'Secret title',
                            'url': 'https://imbi.example.com/tasks/T-1',
                            'project': 'secret-project',
                            'agent': 'secret-agent',
                            'cost_usd': 1.25,
                        }
                    ),
                    self.run_id,
                ),
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        url = f'{self.url}/runs/{self.run_id}'

        async def output() -> dict[str, typing.Any]:
            response = await self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            (ask,) = [
                s for s in response.json()['steps'] if s['node_id'] == 'ask'
            ]
            return ask['output']

        self.assertIsNone(await output())
        user = await self.user_auth()

        async def reader() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user.user,
                session_id='test-session',
                auth_method='jwt',
                permissions={*user.permissions, 'ticket:read'},
            )

        overrides[permissions.get_current_user] = reader
        self.assertEqual((await output())['summary'], 'Secret summary.')
        self.assertEqual((await output())['reason'], 'secret_reason')
        self.assertEqual((await output())['result'], {'secret': True})
        self.assertEqual((await output())['title'], 'Secret title')
        self.assertEqual((await output())['cost_usd'], 1.25)

    async def test_ticket_state_changed_run_hides_ticket_attributes(
        self,
    ) -> None:
        payload = {
            'task_id': 'T-1',
            'agent_id': self.agent,
            'outcome': 'done_acted',
            'title': 'Secret title',
            'url': 'https://imbi.example.com/tasks/T-1',
            'project': 'secret-project',
            'agent': 'secret-agent',
            'cost_usd': 1.25,
        }
        plain = {
            'task_id': 'T-1',
            'agent_id': self.agent,
            'outcome': 'done_acted',
        }
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET payload = %s,'
                " origin_kind = 'ticket_state_changed' WHERE id = %s",
                (workflows.runs.pg_json.Jsonb(payload), self.run_id),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, output) VALUES (%s,'
                " 'start', 'start', 'ticket_state_changed', 'Start',"
                " 'succeeded',"
                ' %s) ON CONFLICT (run_id, node_id) DO UPDATE'
                ' SET node_type = EXCLUDED.node_type,'
                ' output = EXCLUDED.output',
                (self.run_id, workflows.runs.pg_json.Jsonb(payload)),
            )
            # A slack step that rendered {{ trigger.title }}.
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input, output)'
                " VALUES (%s, 'tell', 'tell', 'slack', 'Tell', 'succeeded',"
                ' %s, %s)',
                (
                    self.run_id,
                    workflows.runs.pg_json.Jsonb({'text': 'Secret title'}),
                    workflows.runs.pg_json.Jsonb({'ts': 'Secret title'}),
                ),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET dedupe_key = 'Secret title'"
                ' WHERE id = %s',
                (self.run_id,),
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth

        async def seen() -> list[typing.Any]:
            detail = await self.client.get(f'{self.url}/runs/{self.run_id}')
            self.assertEqual(detail.status_code, 200, detail.text)
            listed = await self.client.get(f'{self.url}/runs')
            self.assertEqual(listed.status_code, 200, listed.text)
            steps = {s['node_id']: s for s in detail.json()['steps']}
            (row,) = listed.json()
            return [
                detail.json()['payload'],
                steps['start']['output'],
                row['payload'],
                steps['tell']['input'],
                steps['tell']['output'],
                steps['tell']['status'],
                detail.json()['dedupe_key'],
                row['dedupe_key'],
            ]

        self.assertEqual(
            await seen(),
            [plain, None, plain, None, None, 'succeeded', None, None],
        )
        user = await self.user_auth()

        async def reader() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user.user,
                session_id='test-session',
                auth_method='jwt',
                permissions={*user.permissions, 'ticket:read'},
            )

        overrides[permissions.get_current_user] = reader
        self.assertEqual(
            await seen(),
            [
                payload,
                payload,
                payload,
                {'text': 'Secret title'},
                {'ts': 'Secret title'},
                'succeeded',
                'Secret title',
                'Secret title',
            ],
        )

    async def test_ticket_state_changed_run_hides_people_and_description(
        self,
    ) -> None:
        payload = {
            'task_id': 'T-1',
            'agent_id': self.agent,
            'outcome': 'done_acted',
            'reason': 'secret_reason',
            'from_state': 'running',
            'to_state': 'needs_review',
            'origin_kind': 'human',
            'owner': 'owner@example.com',
            'assignee_kind': 'person',
            'assignee': 'assignee@example.com',
            'from_assignee_kind': 'agent',
            'from_assignee': 'secret-agent',
            'description': 'Secret description.',
        }
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET payload = %s,'
                " origin_kind = 'ticket_state_changed' WHERE id = %s",
                (workflows.runs.pg_json.Jsonb(payload), self.run_id),
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        url = f'{self.url}/runs/{self.run_id}'
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['payload'],
            {
                'task_id': 'T-1',
                'agent_id': self.agent,
                'outcome': 'done_acted',
                'from_state': 'running',
                'to_state': 'needs_review',
            },
        )
        user = await self.user_auth()

        async def reader() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user.user,
                session_id='test-session',
                auth_method='jwt',
                permissions={*user.permissions, 'ticket:read'},
            )

        overrides[permissions.get_current_user] = reader
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['payload'], payload)

    async def test_open_run_keeps_the_agent_in_use(self) -> None:
        # The run is open on version 1. Version 2 has no agent step.
        slug = self.url.rsplit('/', 1)[1]
        self.assertEqual(
            await self.store.agent_references(self.org, self.agent), 1
        )
        self.assertTrue(
            await self.store.save(
                self.org,
                slug,
                workflows.Definition(
                    name='Agent guard',
                    description='',
                    owner_team_id=self.team,
                    graph={'nodes': [_node('start', 'manual')], 'edges': []},
                    settings={},
                    validation={'issues': []},
                    author=self.email,
                ),
                self.team,
            )
        )
        await self.store.activate(self.org, slug, 2, self.admin, [])
        self.assertEqual(
            await self.store.agent_references(self.org, self.agent), 1
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'succeeded'"
                ' WHERE id = %s',
                (self.run_id,),
            )
        self.assertEqual(
            await self.store.agent_references(self.org, self.agent), 0
        )


class AgentStepRetryTestCase(EngineAgentTaskTestCase):
    """An operator retry of a failed agent step (#856)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.engine_auth = self.test_app.dependency_overrides[
            permissions.get_current_user
        ]
        self.retry_url = f'{self.url}/runs/{self.run_id}/steps/ask/retry'

    def _as_operator(self, *extra: str, email: str | None = None) -> None:
        user_auth = self.user_auth

        async def operator() -> permissions.AuthContext:
            auth = await user_auth()
            auth.permissions = set(PERMISSIONS) | set(extra)
            if email is not None:
                assert auth.user is not None
                auth.user = auth.user.model_copy(update={'email': email})
            return auth

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = operator

    def _as_engine(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.engine_auth

    async def _fail_with_task(self, *, close: bool = True) -> str:
        """Make the step's task, close it as failed, and fail the run as
        the engine does. Return the task's short id. ``close=False``
        leaves the task open, as when the engine's cancel failed."""
        self._as_engine()
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        short_id = response.json()['task_id']
        if close:
            async with self.task_pool.connection() as conn:
                await conn.execute(
                    "UPDATE tickets.tickets SET status = 'closed',"
                    " outcome = 'failed_external',"
                    " outcome_reason = 'ci_unreadable', closed_at = NOW()"
                    ' WHERE organization_id = %s AND short_id = %s',
                    (self.org, short_id),
                )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed',"
                ' port = 1, output = \'{"outcome": "failed_external"}\','
                ' attempt = 3, finished_at = NOW()'
                ' WHERE run_id = %s AND node_id = %s',
                (self.run_id, self.node_id),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                " started_at = NOW() - INTERVAL '1 day', closed_at = NOW()"
                ' WHERE id = %s',
                (self.run_id,),
            )
            await runtime.store_failed_step(conn, uuid.UUID(self.run_id))
        return short_id

    async def _state(self) -> tuple[typing.Any, ...]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT r.status, r.started_at > NOW() - INTERVAL '1 minute',"
                ' s.status, s.task_attempt, s.attempt, s.output'
                ' FROM workflow_runtime.runs AS r'
                ' JOIN workflow_runtime.step_runs AS s ON s.run_id = r.id'
                " WHERE r.id = %s AND s.node_id = 'ask'",
                (self.run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        return tuple(row)

    async def test_retry_makes_a_new_task_with_the_history(self) -> None:
        first = await self._fail_with_task()
        # The author of a note owns the task, not the step owner.
        self._as_operator('workflow:recover', email=self.starter)
        response = await self.client.post(
            self.retry_url, json={'note': 'CI is readable now.'}
        )
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(
            await self._state(), ('running', True, 'running', 1, 1, None)
        )
        # The open run has no failure.
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT failed_step FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            self.assertEqual(await cur.fetchone(), (None,))

        self._as_engine()
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        second = response.json()['task_id']
        self.assertNotEqual(second, first)
        task = await self.tasks.get(self.org, second)
        assert task is not None
        self.assertEqual(task['idempotency_key'], f'{self.run_id}:ask:r1')
        self.assertEqual(task['origin']['workflow_run_id'], self.run_id)
        self.assertEqual(task['origin']['node_key'], 'ask')
        description: str = task['description']
        self.assertTrue(description.startswith('Go.'), description)
        self.assertIn(f'retries {first}', description)
        self.assertIn('`failed_external`: ci_unreadable', description)
        self.assertIn('CI is readable now.', description)
        self.assertIn(self.starter, description)
        self.assertEqual(task['owner'], self.starter)
        # A poll finds the same task.
        again = await self.client.post(self.step_url)
        self.assertEqual(again.json()['task_id'], second)

    async def test_retry_without_a_note_keeps_the_step_owner(self) -> None:
        await self._fail_with_task()
        self._as_operator('workflow:recover', email=self.starter)
        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 204, response.text)
        self._as_engine()
        response = await self.client.post(self.step_url)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(task['owner'], self.admin)
        self.assertNotIn('## Note from', task['description'])

    async def test_note_needs_an_author_who_can_make_tasks(self) -> None:
        await self._fail_with_task()
        # self.email is a developer with no ticket:create in the graph.
        self._as_operator('workflow:recover')
        response = await self.client.post(
            self.retry_url, json={'note': 'Do it my way.'}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((await self._state())[0], 'failed')

    async def test_open_earlier_task_stays_an_orphan(self) -> None:
        """A task whose cancel failed before the retry is still found by
        the orphan sweep after the step runs again."""
        earlier = await self._fail_with_task(close=False)
        self._as_operator('workflow:recover')
        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual((await self._state())[2], 'running')
        self._as_engine()
        response = await self.client.post(self.step_url)
        current = response.json()['task_id']
        orphans = {
            row['short_id']
            for row in await self.runs.orphan_agent_tasks()
            if row['organization_id'] == self.org
        }
        self.assertIn(earlier, orphans)
        self.assertNotIn(current, orphans)
        # The open task has no outcome, so the description claims none.
        task = await self.tasks.get(self.org, current)
        assert task is not None
        self.assertEqual(task['description'], 'Go.')

    async def test_note_stays_when_the_earlier_task_is_gone(self) -> None:
        first = await self._fail_with_task()
        async with self.task_pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.tickets'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, first),
            )
        self._as_operator('workflow:recover', email=self.starter)
        response = await self.client.post(
            self.retry_url, json={'note': 'Use the new token.'}
        )
        self.assertEqual(response.status_code, 204, response.text)
        self._as_engine()
        response = await self.client.post(self.step_url)
        task = await self.tasks.get(self.org, response.json()['task_id'])
        assert task is not None
        self.assertEqual(
            task['description'],
            f'Go.\n\n## Note from {self.starter}\n\nUse the new token.',
        )

    def test_retry_keys_are_reserved(self) -> None:
        step_key = workflow_runs.tickets._STEP_KEY
        run_id = uuid.uuid4()
        self.assertTrue(step_key.match(f'{run_id}:ask'))
        self.assertTrue(step_key.match(f'{run_id}:ask:r12'))
        self.assertFalse(step_key.match(f'{run_id}:ask:x1'))
        self.assertFalse(step_key.match('deploy-42'))

    async def test_refusals(self) -> None:
        await self._fail_with_task()
        self._as_operator()
        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 403)

        self._as_operator('workflow:recover')
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/start/retry'
        )
        self.assertEqual(response.status_code, 409)
        response = await self.client.post(
            f'{self.url}/runs/{uuid.uuid4()}/steps/ask/retry'
        )
        self.assertEqual(response.status_code, 404)

        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 204, response.text)
        # The run is running again: a second retry has nothing to retry.
        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 409)

    async def test_item_step_cannot_retry(self) -> None:
        """A failed step of a for_each item failed its item, not the
        run."""
        await self._agent_run(
            {'agent_id': self.agent, 'instruction': 'Go.'}, for_each=True
        )
        await self._fail_with_task()
        self._as_operator('workflow:recover')
        response = await self.client.post(
            f'{self.url}/runs/{self.run_id}/steps/ask.0/retry'
        )
        self.assertEqual(response.status_code, 409, response.text)

    async def test_step_whose_failed_edge_was_taken_cannot_retry(
        self,
    ) -> None:
        await self._fail_with_task()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions AS v SET graph ='
                " jsonb_set(v.graph, '{edges}', v.graph -> 'edges'"
                ' || \'[{"source": "ask", "port": 1,'
                ' "target": "start"}]\'::jsonb)'
                ' FROM workflow_runtime.runs AS r'
                ' WHERE r.id = %s AND v.workflow_id = r.workflow_id'
                ' AND v.version = r.version',
                (self.run_id,),
            )
        self._as_operator('workflow:recover')
        response = await self.client.post(self.retry_url)
        self.assertEqual(response.status_code, 409)

    async def test_failed_run_is_held_from_archive(self) -> None:
        await self._fail_with_task()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT last_seq FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        run_id = uuid.UUID(self.run_id)
        self.assertFalse(await self.runs.archive(run_id, row[0]))
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs'
                " SET closed_at = NOW() - INTERVAL '8 days' WHERE id = %s",
                (self.run_id,),
            )
        self.assertTrue(await self.runs.archive(run_id, row[0]))


class SideEffectRecoveryTestCase(WorkflowRunTestCase):
    """Operator recovery of ``outcome_unknown`` side effects (#392)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        url = await self._workflow()
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        self.run_id = response.json()['id']
        self.key = workflows.runs.side_effect_key(
            'imbi-workflows', 'step-email', f'{self.run_id}:tell'
        )
        self.addAsyncCleanup(self._forget, str(self.run_id))
        async with self.pool.connection() as conn:
            # Closed before FAILED_RUN_HOLD, so only the key holds the
            # run from archive.
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                " error = 'outcome_unknown',"
                " closed_at = NOW() - INTERVAL '8 days'"
                ' WHERE id = %s',
                (self.run_id,),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, error, input)'
                " VALUES (%s, 'tell', 'tell', 'email', 'Tell', 'failed',"
                " 'outcome_unknown', '{}'),"
                " (%s, 'hold', 'hold', 'email', 'Hold', 'cancelled',"
                ' NULL, NULL)',
                (self.run_id, self.run_id),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key, created_at)'
                " VALUES (%s, NOW() - INTERVAL '1 hour')",
                (self.key,),
            )
        self.recover = f'/organizations/{self.org}/workflow-runs/side-effects'
        self._grant('workflow:recover')

    def _grant(self, *extra: str) -> None:
        overrides = self.test_app.dependency_overrides
        user_auth = overrides[permissions.get_current_user]

        async def current_user() -> permissions.AuthContext:
            auth = await user_auth()
            auth.permissions = set(PERMISSIONS) | set(extra)
            return auth

        overrides[permissions.get_current_user] = current_user

    async def _resolve(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.recover + '/resolve', json={'key': self.key, **body}
        )

    async def _state(self) -> tuple[typing.Any, ...]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            run = await cur.fetchone()
            cur = await conn.execute(
                'SELECT node_id, status FROM workflow_runtime.step_runs'
                ' WHERE run_id = %s ORDER BY node_id',
                (self.run_id,),
            )
            steps = await cur.fetchall()
            cur = await conn.execute(
                'SELECT response FROM workflow_runtime.side_effects'
                ' WHERE key = %s',
                (self.key,),
            )
            effect = await cur.fetchone()
        assert run is not None
        return run[0], dict(steps), effect

    async def test_list_needs_the_permission(self) -> None:
        response = await self.client.get(self.recover)
        self.assertEqual(response.status_code, 200, response.text)
        [effect] = response.json()
        self.assertEqual(effect['key'], self.key)
        self.assertEqual(effect['action'], 'step-email')
        self.assertEqual(effect['node_key'], 'tell')
        self.assertEqual(effect['step_input'], {})
        self.assertTrue(effect['retryable'])

        self._grant()
        response = await self.client.get(self.recover)
        self.assertEqual(response.status_code, 403)

    async def test_fresh_key_is_not_stale(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.side_effects'
                ' SET created_at = NOW() WHERE key = %s',
                (self.key,),
            )
        response = await self.client.get(self.recover)
        self.assertEqual(response.json(), [])
        response = await self._resolve(resolution='clear')
        self.assertEqual(response.status_code, 404)

    async def test_mark_done_and_retry(self) -> None:
        response = await self._resolve(resolution='mark_done', retry=True)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(
            await self._state(),
            (
                'running',
                {'hold': 'pending', 'tell': 'running'},
                ({'recipients': [], 'failed': []},),
            ),
        )
        response = await self.client.get(self.recover)
        self.assertEqual(response.json(), [])

    async def test_clear_without_retry(self) -> None:
        response = await self._resolve(resolution='clear')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(
            await self._state(),
            ('failed', {'hold': 'cancelled', 'tell': 'failed'}, None),
        )

    async def test_refusals_change_nothing(self) -> None:
        before = await self._state()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET log_archived_at = NOW()'
                ' WHERE id = %s',
                (self.run_id,),
            )
        response = await self._resolve(resolution='clear', retry=True)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._state(), before)

        deploy = workflows.runs.side_effect_key(
            'imbi-workflows', 'deployment', f'{self.run_id}:ship'
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key, created_at)'
                " VALUES (%s, NOW() - INTERVAL '1 hour')",
                (deploy,),
            )
        response = await self.client.post(
            self.recover + '/resolve',
            json={'key': deploy, 'resolution': 'mark_done', 'retry': True},
        )
        self.assertEqual(response.status_code, 409)

    async def test_mark_deployment_done(self) -> None:
        deploy = workflows.runs.side_effect_key(
            'imbi-workflows', 'deployment', f'{self.run_id}:ship'
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key, created_at)'
                " VALUES (%s, NOW() - INTERVAL '1 hour')",
                (deploy,),
            )
        response = await self.client.post(
            self.recover + '/resolve',
            json={'key': deploy, 'resolution': 'mark_done'},
        )
        self.assertEqual(response.status_code, 204, response.text)
        call = mock.AsyncMock()
        stored = await self.runs.once(
            'imbi-workflows', 'deployment', f'{self.run_id}:ship', call
        )
        call.assert_not_called()
        project_deployments.DeploymentTriggerResponse.model_validate(stored)

    async def test_person_key_with_run_id_is_not_listed(self) -> None:
        person = workflows.runs.side_effect_key(
            'a@example.com', 'deployment', f'{self.run_id}:ship'
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key, created_at)'
                " VALUES (%s, NOW() - INTERVAL '1 hour')",
                (person,),
            )
        response = await self.client.get(self.recover)
        self.assertNotIn(person, [e['key'] for e in response.json()])
        response = await self.client.post(
            self.recover + '/resolve',
            json={'key': person, 'resolution': 'clear'},
        )
        self.assertEqual(response.status_code, 404)

    async def test_other_org_cannot_see_the_key(self) -> None:
        support.as_org_member(self.test_app, 'another-org')
        response = await self.client.get(self.recover)
        self.assertEqual(response.json(), [])
        response = await self._resolve(resolution='clear')
        self.assertEqual(response.status_code, 404)

    async def test_archive_waits_for_the_key(self) -> None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT last_seq FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        run_id = uuid.UUID(str(self.run_id))
        self.assertFalse(await self.runs.archive(run_id, row[0]))
        await self._resolve(resolution='clear')
        self.assertTrue(await self.runs.archive(run_id, row[0]))

    async def test_archive_ignores_a_person_key(self) -> None:
        await self._resolve(resolution='clear')
        person = workflows.runs.side_effect_key(
            'a@example.com', 'deployment', f'{self.run_id}:ship'
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key) VALUES (%s)',
                (person,),
            )
            self.addAsyncCleanup(self._drop_key, person)
            cur = await conn.execute(
                'SELECT last_seq FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        run_id = uuid.UUID(str(self.run_id))
        self.assertTrue(await self.runs.archive(run_id, row[0]))

    async def _drop_key(self, key: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.side_effects WHERE key = %s',
                (key,),
            )

    async def test_retry_waits_for_a_workflow_delete(self) -> None:
        """WFL-2: a retry and a delete serialize on the workflow row, so
        a deleted workflow has no open run."""
        run_id = uuid.UUID(str(self.run_id))
        async with self.pool.connection() as conn, conn.transaction():
            # The lock that a delete takes before its open-run check.
            cur = await conn.execute(
                'SELECT r.workflow_id FROM workflows.workflows AS w'
                ' JOIN workflow_runtime.runs AS r ON r.workflow_id = w.id'
                ' WHERE r.id = %s FOR UPDATE OF w',
                (run_id,),
            )
            row = await cur.fetchone()
            assert row is not None
            retry = asyncio.create_task(
                self.runs.resolve_side_effect(self.key, None, (run_id, 'tell'))
            )
            await asyncio.wait([retry], timeout=0.3)
            self.assertFalse(retry.done())
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE id = %s', (row[0],)
            )
        self.assertFalse(await retry)
        self.assertEqual((await self._state())[0], 'failed')

    async def test_retry_waits_for_a_running_run_of_the_key(self) -> None:
        response = await self.client.post(
            f'{self.base}/deploy-guard/runs', json={'inputs': {'version': '2'}}
        )
        self.assertEqual(response.status_code, 202, response.text)
        other = response.json()['id']
        self.addAsyncCleanup(self._forget, str(other))
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET concurrency_key = 'k',"
                " status = CASE WHEN id = %s THEN 'running' ELSE status END"
                ' WHERE id IN (%s, %s)',
                (other, self.run_id, other),
            )
        before = await self._state()
        response = await self._resolve(resolution='clear', retry=True)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._state(), before)

    async def test_cancel_request_blocks_a_retry(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET cancel_requested = TRUE'
                ' WHERE id = %s',
                (self.run_id,),
            )
        [effect] = (await self.client.get(self.recover)).json()
        self.assertFalse(effect['retryable'])
        before = await self._state()
        response = await self._resolve(resolution='clear', retry=True)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._state(), before)
        # The transactional guard refuses too.
        self.assertFalse(
            await self.runs.resolve_side_effect(
                self.key, None, (uuid.UUID(str(self.run_id)), 'tell')
            )
        )
        self.assertEqual(await self._state(), before)

    async def test_step_whose_failed_edge_was_taken_is_not_retryable(
        self,
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET port = 1'
                " WHERE run_id = %s AND node_id = 'tell'",
                (self.run_id,),
            )
            await conn.execute(
                'UPDATE workflows.workflow_versions AS v SET graph ='
                " jsonb_set(v.graph, '{edges}', COALESCE(v.graph -> 'edges',"
                ' \'[]\') || \'[{"source": "tell", "port": 1,'
                ' "target": "hold"}]\'::jsonb)'
                ' FROM workflow_runtime.runs AS r'
                ' WHERE r.id = %s AND v.workflow_id = r.workflow_id'
                ' AND v.version = r.version',
                (self.run_id,),
            )
        [effect] = (await self.client.get(self.recover)).json()
        self.assertFalse(effect['retryable'])
        response = await self._resolve(resolution='clear', retry=True)
        self.assertEqual(response.status_code, 409)
        response = await self._resolve(resolution='clear')
        self.assertEqual(response.status_code, 204, response.text)

    # --- Provider reconcile of a deployment key (#678) -----------------

    async def _as_deployment(
        self, found: list[plugin_base.DeploymentRun]
    ) -> mock.AsyncMock:
        """Make the stale key a deployment of the failed step, and patch
        the deployment plugin lookup to return ``found``."""
        deploy = workflows.runs.side_effect_key(
            'imbi-workflows', 'deployment', f'{self.run_id}:tell'
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.side_effects SET key = %s'
                ' WHERE key = %s',
                (deploy, self.key),
            )
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET input = %s'
                " WHERE run_id = %s AND node_id = 'tell'",
                (
                    '{"project_id": "p1", "environment": "staging",'
                    ' "version": "1.2.0"}',
                    self.run_id,
                ),
            )
        self.key = deploy
        resolved = mock.Mock(integration_id='int-1', plugin_slug='github')
        patcher = mock.patch.object(
            project_deployments,
            'find_deployments',
            mock.AsyncMock(return_value=(resolved, found)),
        )
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_find_deployments_reads_the_step_input(self) -> None:
        run = plugin_base.DeploymentRun(run_id='42', status='success')
        find = await self._as_deployment([run])
        response = await self.client.get(
            self.recover + '/deployments', params={'key': self.key}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r['run_id'] for r in response.json()], ['42'])
        args, kwargs = find.call_args
        self.assertEqual(args[1:3], (self.org, 'p1'))
        self.assertEqual(kwargs['environment'], 'staging')
        self.assertEqual(kwargs['ref'], '1.2.0')
        [effect] = (await self.client.get(self.recover)).json()
        self.assertEqual(
            kwargs['since'],
            datetime.datetime.fromisoformat(effect['created_at'])
            - datetime.timedelta(minutes=1),
        )

    async def test_find_deployments_needs_a_deployment_key(self) -> None:
        response = await self.client.get(
            self.recover + '/deployments', params={'key': self.key}
        )
        self.assertEqual(response.status_code, 409, response.text)

    async def test_confirmed_deployment_is_stored_and_retried(self) -> None:
        run = plugin_base.DeploymentRun(run_id='42', status='in_progress')
        find = await self._as_deployment([run])
        response = await self._resolve(
            resolution='mark_done', deployment_run_id='42', retry=True
        )
        self.assertEqual(response.status_code, 204, response.text)
        find.assert_awaited_once()
        args, kwargs = find.call_args
        self.assertEqual(args[1:3], (self.org, 'p1'))
        self.assertEqual(
            (kwargs['environment'], kwargs['ref']), ('staging', '1.2.0')
        )
        status, steps, effect = await self._state()
        self.assertEqual((status, steps['tell']), ('running', 'running'))
        stored = project_deployments.DeploymentTriggerResponse.model_validate(
            effect[0]
        )
        self.assertEqual(
            (stored.run.run_id, stored.plugin_id, stored.plugin_slug),
            ('42', 'int-1', 'github'),
        )

    async def test_unconfirmed_deployment_run_changes_nothing(self) -> None:
        find = await self._as_deployment([])
        before = await self._state()
        response = await self._resolve(
            resolution='mark_done', deployment_run_id='42', retry=True
        )
        self.assertEqual(response.status_code, 409, response.text)
        find.assert_awaited_once()
        self.assertEqual(
            (
                find.call_args.kwargs['environment'],
                find.call_args.kwargs['ref'],
            ),
            ('staging', '1.2.0'),
        )
        response = await self._resolve(
            resolution='clear', deployment_run_id='42'
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._state(), before)

    async def test_rollback_to_last_healthy_has_no_version(self) -> None:
        find = await self._as_deployment([])
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET node_type = 'rollback'"
                " WHERE run_id = %s AND node_id = 'tell'",
                (self.run_id,),
            )
        response = await self.client.get(
            self.recover + '/deployments', params={'key': self.key}
        )
        self.assertEqual(response.status_code, 409, response.text)
        find.assert_not_called()


class RunForTestCase(unittest.TestCase):
    RUN: typing.ClassVar[dict[str, typing.Any]] = {
        'origin_kind': 'manual',
        'payload': {'title': 'x'},
        'dedupe_key': 'secret',
        'concurrency_key': 'secret',
        'error': None,
    }
    STEPS: typing.ClassVar[list[dict[str, typing.Any]]] = [
        {
            'node_type': 'agent',
            'input': {'a': 1},
            'output': {'b': 2},
            'error': None,
        },
        {
            'node_type': 'slack',
            'input': {'text': 's'},
            'output': {'ts': 's'},
            'error': None,
        },
    ]
    QUOTED = "invalid_params: 'Secret title' is not a channel"

    def test_error_quoting_a_ticket_title_keeps_only_the_code(self) -> None:
        run = {
            **self.RUN,
            'origin_kind': 'ticket_state_changed',
            'error': self.QUOTED,
        }
        steps = [{**self.STEPS[1], 'error': self.QUOTED}]
        step = {
            'node_key': 'tell',
            'title': 'Tell',
            'node_type': 'slack',
            'attempt': 1,
            'error': self.QUOTED,
        }
        hidden = mock.Mock(is_admin=False, permissions=set())
        found = workflow_runs._run_for(hidden, run, steps)
        self.assertEqual(found['error'], 'invalid_params')
        self.assertEqual(found['steps'][0]['error'], 'invalid_params')
        listed = workflow_runs._run_for(hidden, {**run, 'origin_kind': 'x'})
        self.assertEqual(listed['error'], 'invalid_params')
        failure = workflow_runs._failure(step, task_content=False)
        assert failure is not None
        self.assertEqual(failure['error'], 'invalid_params')
        reader = mock.Mock(is_admin=False, permissions={'ticket:read'})
        found = workflow_runs._run_for(reader, run, steps)
        self.assertEqual(found['error'], self.QUOTED)
        self.assertEqual(found['steps'][0]['error'], self.QUOTED)
        failure = workflow_runs._failure(step, task_content=True)
        assert failure is not None
        self.assertEqual(failure['error'], self.QUOTED)

    def test_retired_closed_ticket_runs_hide_task_content(self) -> None:
        hidden = mock.Mock(is_admin=False, permissions=set())
        for kind in ('task_completed', 'ticket_closed'):
            run = {**self.RUN, 'origin_kind': kind}
            found = workflow_runs._run_for(hidden, run, self.STEPS[1:])
            self.assertIsNone(found['dedupe_key'], kind)
            self.assertIsNone(found['steps'][0]['input'], kind)

    def test_error_code_needs_a_code_shape(self) -> None:
        self.assertIsNone(workflow_runs._error_code('Secret title failed'))
        self.assertIsNone(workflow_runs._error_code(None))
        self.assertEqual(workflow_runs._error_code('timeout'), 'timeout')

    def test_agent_run_hides_keys_and_step_content(self) -> None:
        auth = mock.Mock(is_admin=False, permissions=set())
        found = workflow_runs._run_for(auth, self.RUN, self.STEPS)
        self.assertIsNone(found['dedupe_key'])
        self.assertIsNone(found['concurrency_key'])
        self.assertEqual(
            [(s['input'], s['output']) for s in found['steps']],
            [(None, None), (None, None)],
        )
        # A manual payload is not task content: only the keys go.
        self.assertEqual(found['payload'], {'title': 'x'})

    def test_ticket_state_changed_list_row_hides_keys(self) -> None:
        auth = mock.Mock(is_admin=False, permissions=set())
        found = workflow_runs._run_for(
            auth, {**self.RUN, 'origin_kind': 'ticket_state_changed'}
        )
        self.assertIsNone(found['dedupe_key'])
        self.assertIsNone(found['concurrency_key'])
        self.assertEqual(found['payload'], {})
        self.assertNotIn('steps', found)

    def test_ticket_commented_run_hides_the_comment(self) -> None:
        """Only what changed stays: the comment, the people, and the
        ticket's text go, also fields that a later release adds."""
        auth = mock.Mock(is_admin=False, permissions=set())
        payload = {
            'task_id': 'T-1',
            'status': 'needs_review',
            'comment': 'Secret comment',
            'author': 'person@example.com',
            'owner': 'owner@example.com',
            'description': 'Secret description',
            'title': 'Secret title',
            'a_later_field': 'Secret',
        }
        found = workflow_runs._run_for(
            auth,
            {
                **self.RUN,
                'origin_kind': 'ticket_commented',
                'payload': payload,
            },
        )
        self.assertEqual(
            found['payload'], {'task_id': 'T-1', 'status': 'needs_review'}
        )

    def test_ticket_fields_changed_run_hides_the_values(self) -> None:
        """The field values are ticket content: only the ticket and its
        status stay."""
        auth = mock.Mock(is_admin=False, permissions=set())
        payload = {
            'task_id': 'T-1',
            'status': 'open',
            'changes': [{'field': 'stage', 'from': None, 'to': 'x'}],
            'field': 'stage',
            'from_value': None,
            'to_value': 'Secret value',
            'custom_fields': {'stage': 'Secret value'},
            'title': 'Secret title',
        }
        found = workflow_runs._run_for(
            auth,
            {
                **self.RUN,
                'origin_kind': 'ticket_fields_changed',
                'payload': payload,
            },
        )
        self.assertIsNone(found['dedupe_key'])
        self.assertEqual(
            found['payload'], {'task_id': 'T-1', 'status': 'open'}
        )

    def test_ticket_labels_changed_run_hides_the_ticket(self) -> None:
        """The labels are ticket content: only the ticket and its
        status stay."""
        auth = mock.Mock(is_admin=False, permissions=set())
        found = workflow_runs._run_for(
            auth,
            {
                **self.RUN,
                'origin_kind': 'ticket_labels_changed',
                'payload': {
                    'task_id': 'T-1',
                    'status': 'open',
                    'added': ['secret-label'],
                    'removed': [],
                    'title': 'Secret title',
                },
            },
        )
        self.assertEqual(
            found['payload'], {'task_id': 'T-1', 'status': 'open'}
        )

    def test_run_without_agent_content_is_unchanged(self) -> None:
        auth = mock.Mock(is_admin=False, permissions=set())
        self.assertEqual(
            workflow_runs._run_for(auth, self.RUN, self.STEPS[1:]),
            {**self.RUN, 'steps': self.STEPS[1:]},
        )

    def test_task_reader_sees_everything(self) -> None:
        auth = mock.Mock(is_admin=False, permissions={'ticket:read'})
        self.assertEqual(
            workflow_runs._run_for(auth, self.RUN, self.STEPS),
            {**self.RUN, 'steps': self.STEPS},
        )


class CheckInputsTestCase(unittest.TestCase):
    def test_text_input_takes_a_string(self) -> None:
        trigger = wf.Node.model_validate(
            _node(
                'start',
                'manual',
                {'inputs': [{'name': 'notes', 'type': 'text'}]},
            )
        )
        manual.check_inputs(trigger, {'notes': 'line 1\nline 2'})
        with self.assertRaises(manual.InvalidInputs) as raised:
            manual.check_inputs(trigger, {'notes': 1})
        self.assertEqual(
            raised.exception.errors, ["Input 'notes' must be a text"]
        )


class EngineAssignTicketTestCase(WorkflowRunTestCase):
    """The engine-only route of the assign_ticket step."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        url = await self._workflow()
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        self.run_id = response.json()['id']
        self.assign_url = (
            f'{url}/runs/{self.run_id}/steps/assign/assign-ticket'
        )
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.addAsyncCleanup(self._cleanup_tasks)
        overrides[tickets._inject_store] = lambda: self.tasks

    async def _cleanup_tasks(self) -> None:
        async with self.task_pool.connection() as conn:
            for table in ('tickets', 'ticket_id_sequences'):
                await conn.execute(
                    f'DELETE FROM tickets.{table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.task_pool.close()

    async def _assign(
        self, roles: dict[str, str], role: str = 'Reviewer'
    ) -> tuple[str, httpx.Response]:
        task, _ = await self.tasks.create(
            tickets.NewTask(
                organization_id=self.org,
                agent_id=None,
                agent_version=None,
                prompt_version=None,
                service_account_id=None,
                title='Review it',
                description='Review it.',
                origin_kind='human',
                origin_id=self.email,
                origin={'kind': 'human'},
                idempotency_key=None,
                owner=self.email,
                budget=None,
                assignee_kind='person',
                assignee='someone@example.com',
                roles=roles,
            ),
            tickets.Actor('human', self.email, 'web'),
            {},
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input)'
                " VALUES (%s, 'assign', 'assign', 'assign_ticket', 'Assign',"
                " 'running', %s)",
                (
                    self.run_id,
                    workflows.runs.pg_json.Jsonb(
                        {'ticket': task['short_id'], 'role': role}
                    ),
                ),
            )
        return str(task['short_id']), await self._post()

    async def _post(self, key: str = 'k1') -> httpx.Response:
        # Keys stay between tests, so each run has its own.
        return await self.client.post(
            self.assign_url,
            headers={'Idempotency-Key': f'{self.run_id}:{key}'},
        )

    async def test_hands_the_ticket_to_the_role(self) -> None:
        short_id, response = await self._assign({'reviewer': self.email})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {'task_id': short_id, 'role': 'reviewer', 'assignee': self.email},
        )
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        self.assertEqual(task['assignee'], self.email)
        # A repeat changes nothing and succeeds, also after the ticket
        # closes, with a new key too.
        response = await self._post()
        self.assertEqual(response.status_code, 200, response.text)
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        response = await self._post('k2')
        self.assertEqual(response.status_code, 200, response.text)

    async def test_role_of_the_initiative(self) -> None:
        short_id, response = await self._assign({})
        self.assertIsNone(response.json()['assignee'])
        await self.make_initiative(self.tasks, {'reviewer': self.email})
        await self.tasks.set_initiative(
            self.org,
            short_id,
            'LEADS',
            tickets.Actor('human', self.email, 'web'),
        )
        response = await self._post('k2')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['assignee'], self.email)

    async def test_replay_keeps_a_later_hand_off(self) -> None:
        short_id, response = await self._assign({'reviewer': self.email})
        self.assertEqual(response.status_code, 200, response.text)
        await self.tasks.hand_off(
            self.org,
            short_id,
            tickets.HandOff('person', assignee='later@example.com'),
            tickets.Actor('human', self.email, 'web'),
        )
        response = await self._post()
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        self.assertEqual(task['assignee'], 'later@example.com')

    async def test_hand_off_refuses_changed_roles(self) -> None:
        short_id, _ = await self._assign({})
        with self.assertRaises(tickets.RolesChanged):
            await self.tasks.hand_off(
                self.org,
                short_id,
                tickets.HandOff('person', assignee=self.email),
                tickets.Actor('system', 'imbi-workflows', 'api'),
                roles_read={'reviewer': self.email},
            )
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        self.assertEqual(task['assignee'], 'someone@example.com')

    async def test_empty_role_changes_nothing(self) -> None:
        short_id, response = await self._assign({})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['assignee'])
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        self.assertEqual(task['assignee'], 'someone@example.com')

    async def test_role_person_not_in_org(self) -> None:
        _, response = await self._assign({'reviewer': 'out@example.com'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'assignee_not_member'}
        )

    async def test_role_person_not_in_org_who_has_the_ticket(self) -> None:
        _, response = await self._assign({'reviewer': 'someone@example.com'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'assignee_not_member'}
        )
