"""Tests for the ``run_swarm`` step routes and the activation check.

These run against the live Postgres that ``root:services`` boots, with
the fixtures of :class:`test_swarms.SwarmTestCase` and an active swarm
``bump``.
"""

import asyncio
import typing
import uuid
from unittest import mock

from psycopg.types import json as pg_json

from apps.api.tests import support
from apps.api.tests.endpoints import test_swarms
from apps.api.tests.endpoints.test_workflow_runs import HeldRunStore, _node
from imbi.api import models, secret_broker, workflows
from imbi.api.auth import organizations
from imbi.api.endpoints import workflow_runs
from imbi.api.endpoints import workflows as workflows_endpoints
from imbi.api.workflows import sweeper, ticket_trigger
from imbi.common.workflows import graph as wf
from imbi.common.workflows.registry import run_swarm


class RunSwarmStepTests(test_swarms.SwarmTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.active_swarm()
        await workflows.initialize()
        self.workflows = workflows.WorkflowStore(self.pool)
        self.runs = HeldRunStore(self.pool)
        overrides = self.test_app.dependency_overrides
        overrides[workflows._inject_store] = lambda: self.workflows
        overrides[workflows.run_store] = lambda: self.runs
        overrides[organizations.member_org_id] = lambda: self.org
        # Activation reads the bindings of HTTP request step secrets.
        await secret_broker.initialize()
        secrets = secret_broker.store.SecretStore(self.pool)
        overrides[secret_broker._inject_store] = lambda: secrets
        self.addAsyncCleanup(self._drop_workflows)
        self.allowed = True
        patcher = mock.patch.object(
            workflow_runs, 'can_run_swarms', self._can_run
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stranger = await self._user()
        self.slug = f'wf-{uuid.uuid4().hex[:8]}'
        await self._workflow({'swarm': 'bump', 'target': 'all_projects'})

    async def _can_run(self, _db: typing.Any, _org: str, email: str) -> bool:
        return self.allowed and email != self.stranger

    async def _user(self, *, is_active: bool = True) -> str:
        email = f'user-{uuid.uuid4().hex[:8]}@example.com'
        await self.graph.execute(
            """
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'User', is_active: {active}}})
            RETURN u.id AS id
            """,
            {'email': email, 'active': is_active},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (u:User {{id: {email}}}) DETACH DELETE u RETURN 1 AS ok',
            {'email': email},
            ['ok'],
        )
        return email

    async def _drop_workflows(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.runs WHERE organization_id = %s',
                (self.org,),
            )
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE organization_id = %s',
                (self.org,),
            )

    async def _workflow(
        self, params: dict[str, typing.Any], trigger: str = 'manual'
    ) -> None:
        nodes = [_node('start', trigger), _node('go', 'run_swarm', params)]
        await self.workflows.create(
            self.org,
            self.slug,
            workflows.Definition(
                name=self.slug,
                description='',
                owner_team_id=self.team_id,
                graph={
                    'nodes': nodes,
                    'edges': [{'source': 'start', 'target': 'go', 'port': 0}],
                },
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.workflows.activate(self.org, self.slug, 1, self.email, [])
        self.workflow = await self.workflows.get(self.org, self.slug)

    async def _run(
        self,
        step_input: dict[str, typing.Any],
        origin: dict[str, typing.Any] | None = None,
        status: str = 'running',
    ) -> str:
        """Start a run whose ``go`` step has ``step_input``."""
        assert self.workflow is not None
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=self.workflow['id'],
                version=1,
                trigger_node_id='start',
                origin_kind='human',
                origin_id=self.email,
                origin=origin or {'kind': 'human', 'user': self.email},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                " node_key, node_type, title, status, input) VALUES (%s, 'go',"
                " 'go', 'run_swarm', 'Go', %s, %s)",
                (run['id'], status, pg_json.Jsonb(step_input)),
            )
        return str(run['id'])

    async def _step(self, run_id: str, suffix: str = '') -> typing.Any:
        self.act_as(
            models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            )
        )
        try:
            return await self.client.post(
                f'/organizations/{self.org}/workflows/{self.slug}/runs/'
                f'{run_id}/steps/go/swarm-run{suffix}'
            )
        finally:
            self.act_as_user()

    async def test_starts_the_run_once_and_returns_it(self) -> None:
        run_id = await self._run({'swarm': 'bump', 'target': 'all_projects'})
        response = await self._step(run_id)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            (body['swarm'], body['state'], body['counts']),
            ('bump', 'selecting', {}),
        )
        again = await self._step(run_id)
        self.assertEqual(again.json()['run_id'], body['run_id'])
        row = await self.swarms.run(self.org, uuid.UUID(body['run_id']))
        assert row is not None
        self.assertEqual(row['target'], {'all_projects': True})
        self.assertEqual(row['started_by'], self.email)
        self.assertEqual(row['origin']['parent_run_id'], run_id)
        self.assertEqual(row['origin']['depth'], 2)
        # The planner ticket carries the depth and the lineage, so a
        # ticket trigger counts the chain on from the swarm run.
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(
            (planner['origin']['depth'], planner['origin']['lineage']),
            (2, run_id),
        )
        self.assertIn('swarm_run', ticket_trigger.CHAINED_KINDS)

    async def test_trigger_project_is_the_project_of_the_origin(self) -> None:
        params = {
            'swarm': 'bump',
            'project_ids': [run_swarm.TRIGGER_PROJECT, self.project2],
        }
        # The engine renders the reference to nothing.
        rendered = {**params, 'project_ids': [None, self.project2]}
        await self.workflows.delete(self.org, self.slug)
        await self._workflow(params, trigger='webhook')
        run_id = await self._run(rendered)
        response = await self._step(run_id)
        self.assertEqual(
            response.json()['detail']['error'], 'trigger_project_missing'
        )
        run_id = await self._run(
            rendered,
            origin={'kind': 'webhook', 'project_id': self.project_id},
        )
        response = await self._step(run_id)
        self.assertEqual(response.status_code, 200, response.text)
        row = await self.swarms.run(
            self.org, uuid.UUID(response.json()['run_id'])
        )
        assert row is not None
        self.assertEqual(
            row['target']['project_ids'], [self.project_id, self.project2]
        )

    async def test_refusals(self) -> None:
        cases: list[tuple[str, dict[str, typing.Any], int, str]] = [
            (
                'missing swarm',
                {'swarm_input': 'nope'},
                404,
                'swarm_not_found',
            ),
            ('forbidden', {'allowed': False}, 403, 'forbidden'),
            (
                'too deep',
                {'origin': {'depth': ticket_trigger.MAX_DEPTH}},
                409,
                'lineage_limit_reached',
            ),
            ('not running', {'status': 'succeeded'}, 409, 'step_not_running'),
            ('bad target', {'target': 'project_type'}, 422, 'invalid_inputs'),
        ]
        for name, case, status, error in cases:
            with self.subTest(name):
                self.allowed = case.get('allowed', True)
                run_id = await self._run(
                    {
                        'swarm': case.get('swarm_input', 'bump'),
                        'target': case.get('target', 'all_projects'),
                    },
                    origin=case.get('origin'),
                    status=case.get('status', 'running'),
                )
                response = await self._step(run_id)
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()['detail']['error'], error)

    async def test_active_version_with_jira_action_cannot_run(self) -> None:
        # A version activated before swarms lost Jira access.
        jira = {
            **test_swarms.DEFINITION,
            'actions': [{'name': 'ticket', 'type': 'jira', 'task': 'x'}],
        }
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_versions SET definition = %s'
                ' WHERE organization_id = %s',
                (pg_json.Jsonb(jira), self.org),
            )
        run_id = await self._run({'swarm': 'bump', 'target': 'all_projects'})
        response = await self._step(run_id)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('jira action not supported', response.text)
        response = await self.client.get(f'{self.base}/bump/runs')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), [])

    async def _seed_lineage(self, count: int) -> None:
        assert self.workflow is not None
        await support.seed_lineage(
            self.pool, self.org, self.workflow['id'], self.email, count
        )

    async def _lineage_run(self) -> str:
        return await self._run(
            {'swarm': 'bump', 'target': 'all_projects'},
            origin={'kind': 'workflow', 'depth': 1, 'lineage': 'L'},
        )

    async def test_swarm_runs_count_in_the_lineage(self) -> None:
        await self._seed_lineage(ticket_trigger.MAX_LINEAGE_RUNS - 1)
        response = await self._step(await self._lineage_run())
        self.assertEqual(response.status_code, 200, response.text)
        # The swarm run is the last run that the lineage can start.
        response = await self._step(await self._lineage_run())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'lineage_limit_reached'
        )

    async def test_concurrent_swarm_runs_of_one_lineage_keep_the_cap(
        self,
    ) -> None:
        # The two steps have different swarm run keys, so only the lock
        # of the lineage keeps them from both passing the count.
        await self._seed_lineage(ticket_trigger.MAX_LINEAGE_RUNS - 1)
        urls = [
            f'/organizations/{self.org}/workflows/{self.slug}/runs/'
            f'{await self._lineage_run()}/steps/go/swarm-run'
            for _ in range(2)
        ]
        self.act_as(
            models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            )
        )
        requests: list[asyncio.Task[typing.Any]] = []
        try:
            async with self.runs.lineage_lock(self.org, 'L') as holder:
                requests = [
                    asyncio.create_task(self.client.post(url)) for url in urls
                ]
                await support.until_blocked_by(self.pool, holder, 2)
        finally:
            responses = await asyncio.gather(*requests, return_exceptions=True)
            self.act_as_user()
        self.assertEqual(
            sorted(r.status_code for r in responses), [200, 409], responses
        )

    async def test_origin_person_who_cannot_run_swarms_is_forbidden(
        self,
    ) -> None:
        # The activator can run swarms; the person who started the run
        # cannot, so the run cannot start a swarm for them.
        run_id = await self._run(
            {'swarm': 'bump', 'target': 'all_projects'},
            origin={'kind': 'human', 'user': self.stranger},
        )
        response = await self._step(run_id)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], 'forbidden')

    async def test_unavailable_origin_person_is_principal_unavailable(
        self,
    ) -> None:
        # A missing or a deactivated person gets its own code, not
        # ``forbidden``, even when ``can_run_swarms`` would pass.
        inactive = await self._user(is_active=False)
        cases = [
            ('nobody@example.com', 'is not an Imbi user'),
            (inactive, 'is not an active user'),
        ]
        for person, message in cases:
            with self.subTest(person):
                run_id = await self._run(
                    {'swarm': 'bump', 'target': 'all_projects'},
                    origin={'kind': 'human', 'user': person},
                )
                response = await self._step(run_id)
                self.assertEqual(response.status_code, 409, response.text)
                detail = response.json()['detail']
                self.assertEqual(detail['error'], 'principal_unavailable')
                self.assertIs(detail['retry'], False)
                self.assertEqual(detail['message'], f'{person} {message}')
                self.assertIsNone(
                    await self.swarms.run(
                        self.org,
                        workflow_runs._swarm_run_id(self.org, f'{run_id}:go'),
                    )
                )

    async def test_cancel_cancels_the_swarm_run(self) -> None:
        run_id = await self._run({'swarm': 'bump', 'target': 'all_projects'})
        # No swarm run yet: nothing to cancel.
        response = await self._step(run_id, '/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        swarm_run = (await self._step(run_id)).json()['run_id']
        response = await self._step(run_id, '/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        row = await self.swarms.run(self.org, uuid.UUID(swarm_run))
        assert row is not None
        self.assertEqual(row['state'], 'cancelled')

    async def test_sweeper_cancels_the_swarm_run_of_an_ended_step(
        self,
    ) -> None:
        run_id = await self._run({'swarm': 'bump', 'target': 'all_projects'})
        swarm_run = uuid.UUID((await self._step(run_id)).json()['run_id'])

        async def sweep() -> int:
            return await sweeper.cancel_orphan_swarm_runs(
                self.runs, self.swarms, self.store
            )

        # The step waits: the swarm run stays.
        self.assertEqual(await sweep(), 0)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'failed'"
                " WHERE run_id = %s AND node_id = 'go'",
                (run_id,),
            )
        self.assertEqual(await sweep(), 1)
        row = await self.swarms.run(self.org, swarm_run)
        assert row is not None
        self.assertEqual(row['state'], 'cancelled')
        self.assertEqual(await sweep(), 0)

    async def test_sweeper_finds_the_swarm_run_of_an_archived_run(
        self,
    ) -> None:
        run_id = await self._run({'swarm': 'bump', 'target': 'all_projects'})
        swarm_run = uuid.UUID((await self._step(run_id)).json()['run_id'])
        # The archive of the closed parent run deleted its step rows.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'cancelled'"
                ' WHERE id = %s',
                (run_id,),
            )
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs WHERE run_id = %s',
                (run_id,),
            )
        found = await sweeper.cancel_orphan_swarm_runs(
            self.runs, self.swarms, self.store
        )
        self.assertEqual(found, 1)
        row = await self.swarms.run(self.org, swarm_run)
        assert row is not None
        self.assertEqual(row['state'], 'cancelled')

    async def test_trigger_project_check_reads_the_target(self) -> None:
        cases: list[tuple[dict[str, typing.Any], bool]] = [
            ({'project_ids': [run_swarm.TRIGGER_PROJECT]}, True),
            (
                {
                    'target': 'all_projects',
                    'project_ids': [run_swarm.TRIGGER_PROJECT],
                },
                False,
            ),
            ({'project_ids': 42}, False),
        ]
        for params, refused in cases:
            with self.subTest(params):
                graph = wf.Graph.model_validate(
                    {
                        'nodes': [
                            _node('start', 'manual'),
                            _node('go', 'run_swarm', params),
                        ],
                        'edges': [],
                    }
                )
                result = wf.ValidationResult(issues=[])
                workflows_endpoints._check_trigger_project(graph, result)
                self.assertEqual(bool(result.issues), refused)

    async def test_activation_needs_an_active_swarm(self) -> None:
        self.permissions |= {'workflow:write', 'workflow:read'}
        for swarm, code in (('nope', 'swarm_not_found'), ('bump', None)):
            with self.subTest(swarm):
                await self.workflows.delete(self.org, self.slug)
                await self._workflow(
                    {'swarm': swarm, 'target': 'all_projects'}
                )
                response = await self.client.post(
                    f'/organizations/{self.org}/workflows/{self.slug}/activate'
                )
                if code is None:
                    self.assertEqual(response.status_code, 200, response.text)
                    continue
                issues = response.json()['detail']['issues']
                self.assertIn(code, [i['code'] for i in issues])
