"""Tests for the ``run_workflow`` step routes and reconcile.

These run against the live Postgres that ``root:services`` boots. The
engine is not running: a started child run stays ``queued``.
"""

import asyncio
import typing
import unittest
import uuid

import psycopg
import psycopg_pool
from psycopg.types import json as pg_json

from apps.api.tests.endpoints.test_workflow_runs import (
    HeldRunStore,
    WorkflowRunTestCase,
    _node,
)
from imbi.api import models, workflows
from imbi.api.auth import organizations, permissions
from imbi.api.workflows import manual, sweeper, ticket_trigger
from imbi.common import settings as imbi_settings
from imbi.common.workflows import graph as wf

INPUTS = [
    {'name': 'count', 'type': 'number'},
    {'name': 'flag', 'type': 'boolean'},
    {'name': 'name', 'type': 'string'},
]

GOOD_INPUTS: dict[str, typing.Any] = {
    'count': 3,
    'flag': True,
    'name': 'web',
}


class MissedLookupRunStore(HeldRunStore):
    """Misses the first lookup of a child run, as a request does that
    looks before an overlapping request writes the child run."""

    missed = False

    async def child_run(
        self, organization_id: str, parent_run_id: uuid.UUID, key: str
    ) -> workflows.Row | None:
        if not self.missed:
            self.missed = True
            return None
        return await super().child_run(organization_id, parent_run_id, key)


class EngineRunWorkflowTestCase(WorkflowRunTestCase):
    """The engine-only routes of a ``run_workflow`` step."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.target = f'target-{uuid.uuid4().hex[:8]}'
        await self._target()
        parent = f'parent-{uuid.uuid4().hex[:8]}'
        await self._create(
            parent,
            [
                _node('start', 'manual'),
                _node(
                    'go',
                    'run_workflow',
                    {'workflow': self.target, 'inputs': GOOD_INPUTS},
                ),
            ],
        )
        self.parent = await self.store.get(self.org, parent)
        assert self.parent is not None
        self.parent_url = f'{self.base}/{parent}'
        await self._parent_run()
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

    async def _create(
        self,
        slug: str,
        nodes: list[dict[str, typing.Any]],
        activated_by: str | None = None,
        settings: dict[str, typing.Any] | None = None,
    ) -> None:
        await self.store.create(
            self.org,
            slug,
            workflows.Definition(
                name=slug,
                description='',
                owner_team_id=self.team,
                graph={'nodes': nodes, 'edges': []},
                settings=settings or {},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.store.activate(
            self.org, slug, 1, activated_by or self.email, []
        )

    async def _target(self, **params: typing.Any) -> None:
        await self._create(
            self.target,
            [_node('start', 'manual', {'inputs': INPUTS, **params})],
        )

    async def _new_target(
        self,
        nodes: list[dict[str, typing.Any]],
        settings: dict[str, typing.Any] | None = None,
    ) -> None:
        """Make ``nodes`` the graph of a new target of the ``go`` step."""
        self.target = f'target-{uuid.uuid4().hex[:8]}'
        await self._create(self.target, nodes, settings=settings)
        await self._parent_run(
            {'workflow': self.target, 'inputs': GOOD_INPUTS}
        )

    async def _parent_run(
        self,
        step_input: dict[str, typing.Any] | None = None,
        *,
        origin: dict[str, typing.Any] | None = None,
        activated_by: str | None = None,
        status: str = 'running',
    ) -> None:
        """Start a parent run whose ``go`` step has ``step_input``."""
        assert self.parent is not None
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=self.parent['id'],
                version=1,
                trigger_node_id='start',
                origin_kind='human',
                origin_id=self.email,
                origin=origin or {'kind': 'human', 'user': self.email},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=activated_by or self.email,
            )
        )
        self.run_id = str(run['id'])
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                " node_key, node_type, title, status, input) VALUES (%s, 'go',"
                " 'go', 'run_workflow', 'Go', %s, %s)",
                (
                    self.run_id,
                    status,
                    pg_json.Jsonb(
                        step_input
                        or {'workflow': self.target, 'inputs': GOOD_INPUTS}
                    ),
                ),
            )
        self.step_url = (
            f'{self.parent_url}/runs/{self.run_id}/steps/go/run-workflow'
        )

    async def _child(self) -> dict[str, typing.Any] | None:
        return await self.runs.child_run(
            self.org, uuid.UUID(self.run_id), f'{self.run_id}:go'
        )

    async def _sql(self, query: str, *params: typing.Any) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(query, params)  # pyright: ignore[reportArgumentType]

    async def _user(
        self,
        *,
        is_active: bool = True,
        is_admin: bool = False,
        team: bool = False,
    ) -> str:
        """Create a user, a member of the owner team with ``team``."""
        email = f'user-{uuid.uuid4().hex[:8]}@example.com'
        await self.graph.execute(
            """
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'User', is_active: {active},
                             is_admin: {admin}}})
            RETURN u.id AS id
            """,
            {'email': email, 'active': is_active, 'admin': is_admin},
            ['id'],
        )
        if team:
            await self.graph.execute(
                """
                MATCH (u:User {{id: {email}}}), (t:Team {{id: {team}}})
                CREATE (u)-[:MEMBER_OF]->(t)
                RETURN 1 AS ok
                """,
                {'email': email, 'team': self.team},
                ['ok'],
            )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (u:User {{id: {email}}}) DETACH DELETE u RETURN 1 AS ok',
            {'email': email},
            ['ok'],
        )
        return email

    async def _start_child(self) -> dict[str, typing.Any]:
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        return typing.cast(dict[str, typing.Any], response.json())

    async def _seed_lineage(
        self, kind: str, count: int, lineage: str = 'L'
    ) -> None:
        """Write ``count`` closed runs of origin ``kind`` in ``lineage``."""
        target = await self.store.get(self.org, self.target)
        assert target is not None
        await self._sql(
            'INSERT INTO workflow_runtime.runs (id, organization_id,'
            ' workflow_id, version, trigger_node_id, origin_kind, origin_id,'
            ' origin, activated_by, status) SELECT gen_random_uuid(), %s,'
            " %s, 1, 'start', %s, gen_random_uuid()::text, %s, %s,"
            " 'succeeded' FROM generate_series(1, %s)",
            self.org,
            target['id'],
            kind,
            pg_json.Jsonb({'kind': kind, 'lineage': lineage}),
            self.email,
            count,
        )

    async def _write_child(self, key: str) -> dict[str, typing.Any]:
        """Write the child run of ``go``, as a request with ``key`` that
        holds the key's lock does."""
        target = await self.store.get(self.org, self.target)
        assert target is not None
        child, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=target['id'],
                version=1,
                trigger_node_id='start',
                origin_kind='workflow',
                origin_id=self.run_id,
                origin={'kind': 'workflow', 'parent_node_id': 'go'},
                idempotency_key=key,
                payload=GOOD_INPUTS,
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        return child

    async def _until_blocked_by(
        self, holder: psycopg.AsyncConnection[typing.Any], count: int = 1
    ) -> None:
        """Return once ``count`` backends wait for an advisory lock of
        ``holder``."""
        pid = holder.info.backend_pid
        async with asyncio.timeout(10):
            while True:
                async with self.pool.connection() as conn:
                    cur = await conn.execute(
                        'SELECT count(*) FROM pg_locks'
                        " WHERE locktype = 'advisory' AND NOT granted"
                        ' AND %s = ANY(pg_blocking_pids(pid))',
                        (pid,),
                    )
                    row = await cur.fetchone()
                    assert row is not None
                    if row[0] >= count:
                        return
                await asyncio.sleep(0.02)

    def _as_user(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth

    def _assert_refused(
        self, response: typing.Any, status: int, code: str
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['error'], code)
        self.assertIs(detail['retry'], False)


class StartChildRunTestCase(EngineRunWorkflowTestCase):
    async def test_starts_a_child_run_of_the_target(self) -> None:
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        child = await self._child()
        assert child is not None
        self.assertEqual(
            response.json(),
            {
                'workflow': self.target,
                'run_id': str(child['id']),
                'status': 'queued',
            },
        )
        self.assertEqual(child['origin_kind'], 'workflow')
        self.assertEqual(child['origin_id'], self.run_id)
        self.assertEqual(
            child['origin'],
            {
                'kind': 'workflow',
                'parent_run_id': self.run_id,
                'parent_workflow': self.parent_url.rsplit('/', 1)[1],
                'parent_node_id': 'go',
                'depth': 2,
                'lineage': self.run_id,
                'user': self.email,
            },
        )
        self.assertEqual(child['payload'], GOOD_INPUTS)
        self.assertEqual(child['trigger_node_id'], 'start')

    async def test_child_continues_the_parent_lineage(self) -> None:
        await self._parent_run(
            origin={'kind': 'ticket_state_changed', 'depth': 2, 'lineage': 'L'}
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        child = await self._child()
        assert child is not None
        self.assertEqual(child['origin']['depth'], 3)
        self.assertEqual(child['origin']['lineage'], 'L')
        self.assertNotIn('user', child['origin'])

    async def test_converts_rendered_strings_to_the_input_types(self) -> None:
        await self._parent_run(
            {
                'workflow': self.target,
                'inputs': {'count': '2.5', 'flag': 'FALSE', 'name': 'web'},
            }
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        child = await self._child()
        assert child is not None
        self.assertEqual(
            child['payload'], {'count': 2.5, 'flag': False, 'name': 'web'}
        )

    async def test_repeat_returns_the_first_child_with_no_checks(
        self,
    ) -> None:
        first = await self._start_child()
        await self._seed_lineage(
            'workflow', ticket_trigger.MAX_LINEAGE_RUNS, self.run_id
        )
        await self._sql(
            'UPDATE workflows.workflow_versions SET graph = %s'
            ' WHERE workflow_id = (SELECT id FROM workflows.workflows'
            ' WHERE organization_id = %s AND slug = %s)',
            pg_json.Jsonb(
                {
                    'nodes': [
                        _node(
                            'start',
                            'manual',
                            {'inputs': [{'name': 'other'}], 'who': 'admins'},
                        )
                    ],
                    'edges': [],
                }
            ),
            self.org,
            self.target,
        )
        await self._sql(
            'UPDATE workflow_runtime.step_runs SET input = %s'
            ' WHERE run_id = %s',
            pg_json.Jsonb({'workflow': self.target, 'inputs': {}}),
            self.run_id,
        )
        await self._sql(
            "UPDATE workflows.workflows SET status = 'paused'"
            ' WHERE organization_id = %s AND slug = %s',
            self.org,
            self.target,
        )
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET status = 'succeeded'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        again = await self.client.post(self.step_url)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()['run_id'], first['run_id'])

    async def test_overlapping_repeat_gets_the_child_not_a_refusal(
        self,
    ) -> None:
        """A repeat that arrives while the first request holds the key
        waits for it, and gets its child run even when a check would now
        refuse."""
        key = f'{self.run_id}:go'
        async with self.runs.key_lock(self.org, key) as holder:
            repeat = asyncio.create_task(self.client.post(self.step_url))
            await self._until_blocked_by(holder)
            first = await self._write_child(key)
            await self._sql(
                "UPDATE workflows.workflows SET status = 'paused'"
                ' WHERE id = %s',
                first['workflow_id'],
            )
        response = await repeat
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['run_id'], str(first['id']))

    async def test_refused_repeat_that_missed_the_child_gets_it(
        self,
    ) -> None:
        """A repeat whose lookup ran before the first request wrote the
        child run gets that run when a check would now refuse."""
        first = await self._write_child(f'{self.run_id}:go')
        await self._sql(
            "UPDATE workflows.workflows SET status = 'paused' WHERE id = %s",
            first['workflow_id'],
        )
        runs = MissedLookupRunStore(self.pool)
        self.test_app.dependency_overrides[workflows.run_store] = lambda: runs
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['run_id'], str(first['id']))

    async def test_step_that_is_not_running_starts_nothing(self) -> None:
        await self._parent_run(status='succeeded')
        self._assert_refused(
            await self.client.post(self.step_url), 409, 'step_not_running'
        )
        self.assertIsNone(await self._child())

    async def test_other_step_type_is_refused(self) -> None:
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET node_type = 'agent'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 409, response.text)

    async def test_only_the_engine_can_call(self) -> None:
        self._as_user()
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIsNone(await self._child())

    async def test_requests_use_one_connection_of_the_run_pool(
        self,
    ) -> None:
        """A request never holds two connections of the run store's
        pool, so starts and cancels beyond the pool size cannot wait
        on each other for one."""
        pool: psycopg_pool.AsyncConnectionPool[
            psycopg.AsyncConnection[typing.Any]
        ] = psycopg_pool.AsyncConnectionPool(
            conninfo=str(imbi_settings.Postgres().url),
            min_size=1,
            max_size=1,
            timeout=5,
            open=False,
        )
        await pool.open()
        self.addAsyncCleanup(pool.close)
        self.test_app.dependency_overrides[workflows.run_store] = (
            lambda: HeldRunStore(pool)
        )
        responses = await asyncio.wait_for(
            asyncio.gather(
                *(self.client.post(self.step_url) for _ in range(3)),
                self.client.post(f'{self.step_url}/cancel'),
            ),
            30,
        )
        for response in responses:
            self.assertLess(response.status_code, 300, response.text)
        self.assertEqual(
            len({response.json()['run_id'] for response in responses[:3]}),
            1,
        )


class DuplicateChildRunTestCase(EngineRunWorkflowTestCase):
    """A child run dedupes as a run that a service starts does."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._new_target(
            [_node('start', 'manual', {'inputs': INPUTS})],
            {
                'dedupe_key': '{{ trigger.name }}',
                'dedupe_window_seconds': 3600,
            },
        )

    async def test_repeat_of_the_key_is_skipped(self) -> None:
        first = await self._start_child()
        self.assertEqual(first['status'], 'queued')
        await self._parent_run(
            {'workflow': self.target, 'inputs': GOOD_INPUTS}
        )
        second = await self._start_child()
        self.assertNotEqual(second['run_id'], first['run_id'])
        self.assertEqual(second['status'], 'skipped')
        child = await self._child()
        assert child is not None
        self.assertEqual(str(child['duplicate_of']), first['run_id'])

    async def test_other_key_starts(self) -> None:
        await self._start_child()
        await self._parent_run(
            {'workflow': self.target, 'inputs': {**GOOD_INPUTS, 'name': 'db'}}
        )
        self.assertEqual((await self._start_child())['status'], 'queued')

    async def test_repeat_of_a_failed_run_starts(self) -> None:
        first = await self._start_child()
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'failed' WHERE id = %s",
            first['run_id'],
        )
        await self._parent_run(
            {'workflow': self.target, 'inputs': GOOD_INPUTS}
        )
        self.assertEqual((await self._start_child())['status'], 'queued')


class ChildRunRefusalTestCase(EngineRunWorkflowTestCase):
    async def test_missing_target_is_workflow_not_found(self) -> None:
        await self._parent_run({'workflow': 'no-such', 'inputs': {}})
        self._assert_refused(
            await self.client.post(self.step_url), 404, 'workflow_not_found'
        )

    async def test_paused_target_is_workflow_not_active(self) -> None:
        await self._sql(
            "UPDATE workflows.workflows SET status = 'paused'"
            ' WHERE organization_id = %s AND slug = %s',
            self.org,
            self.target,
        )
        self._assert_refused(
            await self.client.post(self.step_url), 409, 'workflow_not_active'
        )

    async def test_unknown_trigger_is_no_manual_trigger(self) -> None:
        await self._parent_run(
            {
                'workflow': self.target,
                'trigger': 'other',
                'inputs': GOOD_INPUTS,
            }
        )
        self._assert_refused(
            await self.client.post(self.step_url), 422, 'no_manual_trigger'
        )

    async def test_wrong_inputs_are_invalid_inputs(self) -> None:
        cases: list[dict[str, typing.Any]] = [
            {**GOOD_INPUTS, 'count': 'many'},
            {**GOOD_INPUTS, 'flag': 'yes'},
            {**GOOD_INPUTS, 'name': None},
            {**GOOD_INPUTS, 'extra': 'x'},
            {'count': 1, 'flag': True},
        ]
        for inputs in cases:
            with self.subTest(inputs=inputs):
                await self._parent_run(
                    {'workflow': self.target, 'inputs': inputs}
                )
                self._assert_refused(
                    await self.client.post(self.step_url),
                    422,
                    'invalid_inputs',
                )
                self.assertIsNone(await self._child())

    async def test_activator_outside_the_owner_team_is_forbidden(
        self,
    ) -> None:
        await self._parent_run(activated_by=await self._user())
        self._assert_refused(
            await self.client.post(self.step_url), 403, 'forbidden'
        )

    async def test_origin_person_outside_the_owner_team_is_forbidden(
        self,
    ) -> None:
        # The activator passes ``who``; the person who started the parent
        # does not, so the parent cannot start the target for them.
        await self._parent_run(
            origin={'kind': 'human', 'user': await self._user()}
        )
        self._assert_refused(
            await self.client.post(self.step_url), 403, 'forbidden'
        )
        self.assertIsNone(await self._child())

    async def test_missing_origin_person_is_principal_unavailable(
        self,
    ) -> None:
        await self._parent_run(
            origin={'kind': 'human', 'user': 'nobody@example.com'}
        )
        response = await self.client.post(self.step_url)
        self._assert_refused(response, 409, 'principal_unavailable')
        self.assertIn('nobody@example.com is not an Imbi user', response.text)
        self.assertIsNone(await self._child())

    async def test_inactive_origin_person_is_principal_unavailable(
        self,
    ) -> None:
        # Deactivated, but still a member of the owner team.
        person = await self._user(is_active=False, team=True)
        await self._parent_run(origin={'kind': 'human', 'user': person})
        response = await self.client.post(self.step_url)
        self._assert_refused(response, 409, 'principal_unavailable')
        self.assertIn(f'{person} is not an active user', response.text)
        self.assertIsNone(await self._child())

    async def test_owner_team_needs_an_active_member(self) -> None:
        # The child route refuses an inactive person first, so check
        # ``who`` directly.
        person = await self._user(is_active=False, team=True)
        trigger = wf.Node.model_validate(_node('start', 'manual'))
        with self.assertRaises(manual.Forbidden):
            await manual.check_who(
                self.graph, trigger, self.team, person, False
            )
        await manual.check_who(
            self.graph, trigger, self.team, self.email, False
        )

    async def test_admin_activator_passes_who(self) -> None:
        admin = f'admin-{uuid.uuid4().hex[:8]}@example.com'
        await self.graph.execute(
            """
            CREATE (u:User {{id: {admin}, email: {admin},
                             display_name: 'Admin', is_active: true,
                             is_admin: true}})
            RETURN u.id AS id
            """,
            {'admin': admin},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (u:User {{id: {admin}}}) DELETE u RETURN 1 AS ok',
            {'admin': admin},
            ['ok'],
        )
        await self._parent_run(activated_by=admin)
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_anyone_target_passes_any_activator(self) -> None:
        self.target = f'target-{uuid.uuid4().hex[:8]}'
        await self._target(who='anyone')
        await self._parent_run(
            {'workflow': self.target, 'inputs': GOOD_INPUTS},
            activated_by='stranger@example.com',
        )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_admins_target_forbids_a_non_admin_activator(
        self,
    ) -> None:
        await self._new_target(
            [_node('start', 'manual', {'inputs': INPUTS, 'who': 'admins'})]
        )
        self._assert_refused(
            await self.client.post(self.step_url), 403, 'forbidden'
        )

    async def test_inactive_admin_activator_is_principal_unavailable(
        self,
    ) -> None:
        await self._parent_run(
            activated_by=await self._user(is_active=False, is_admin=True)
        )
        self._assert_refused(
            await self.client.post(self.step_url),
            409,
            'principal_unavailable',
        )
        self.assertIsNone(await self._child())

    async def test_target_without_a_manual_trigger_is_refused(self) -> None:
        await self._new_target([_node('start', 'webhook')])
        self._assert_refused(
            await self.client.post(self.step_url), 422, 'no_manual_trigger'
        )

    async def test_two_manual_triggers_need_a_name(self) -> None:
        await self._new_target(
            [
                _node('one', 'manual', {'inputs': INPUTS}),
                _node('two', 'manual', {'inputs': INPUTS}),
            ]
        )
        self._assert_refused(
            await self.client.post(self.step_url), 422, 'no_manual_trigger'
        )

    async def test_empty_concurrency_key_is_invalid_inputs(self) -> None:
        await self._new_target(
            [_node('start', 'manual', {'inputs': INPUTS})],
            settings={
                'concurrency_mode': 'one_per_key',
                'concurrency_key': '{{ trigger.name }}',
            },
        )
        await self._parent_run(
            {'workflow': self.target, 'inputs': {**GOOD_INPUTS, 'name': ''}}
        )
        self._assert_refused(
            await self.client.post(self.step_url), 422, 'invalid_inputs'
        )
        self.assertIsNone(await self._child())

    async def test_parent_below_the_depth_limit_starts_a_child(self) -> None:
        await self._parent_run(
            origin={
                'kind': 'ticket_state_changed',
                'depth': ticket_trigger.MAX_DEPTH - 1,
                'lineage': 'L',
            }
        )
        await self._start_child()
        child = await self._child()
        assert child is not None
        self.assertEqual(child['origin']['depth'], ticket_trigger.MAX_DEPTH)

    async def test_lineage_below_the_limit_starts_a_child(self) -> None:
        await self._seed_lineage(
            'workflow', ticket_trigger.MAX_LINEAGE_RUNS - 1
        )
        await self._parent_run(
            origin={'kind': 'workflow', 'depth': 1, 'lineage': 'L'}
        )
        await self._start_child()

    async def test_mixed_lineage_is_lineage_limit_reached(self) -> None:
        third = ticket_trigger.MAX_LINEAGE_RUNS // 3
        await self._seed_lineage('ticket_state_changed', third)
        await self._seed_lineage('ticket_commented', third)
        await self._seed_lineage(
            'workflow', ticket_trigger.MAX_LINEAGE_RUNS - 2 * third
        )
        await self._parent_run(
            origin={'kind': 'workflow', 'depth': 1, 'lineage': 'L'}
        )
        self._assert_refused(
            await self.client.post(self.step_url),
            409,
            'lineage_limit_reached',
        )

    async def test_concurrent_children_of_one_lineage_keep_the_cap(
        self,
    ) -> None:
        # Two parent runs of lineage L have different child keys, so only
        # the lineage lock keeps them from both passing the count.
        await self._seed_lineage(
            'workflow', ticket_trigger.MAX_LINEAGE_RUNS - 1
        )
        origin = {'kind': 'workflow', 'depth': 1, 'lineage': 'L'}
        await self._parent_run(origin=origin)
        first = self.step_url
        await self._parent_run(origin=origin)
        async with self.runs.lineage_lock(self.org, 'L') as holder:
            requests = [
                asyncio.create_task(self.client.post(url))
                for url in (first, self.step_url)
            ]
            await self._until_blocked_by(holder, 2)
        responses = await asyncio.gather(*requests)
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])

    async def test_too_deep_is_lineage_limit_reached(self) -> None:
        await self._parent_run(
            origin={
                'kind': 'ticket_state_changed',
                'depth': ticket_trigger.MAX_DEPTH,
                'lineage': 'L',
            }
        )
        self._assert_refused(
            await self.client.post(self.step_url),
            409,
            'lineage_limit_reached',
        )

    async def test_full_lineage_is_lineage_limit_reached(self) -> None:
        await self._seed_lineage('workflow', ticket_trigger.MAX_LINEAGE_RUNS)
        await self._parent_run(
            origin={'kind': 'workflow', 'depth': 1, 'lineage': 'L'}
        )
        self._assert_refused(
            await self.client.post(self.step_url),
            409,
            'lineage_limit_reached',
        )


class CancelChildRunTestCase(EngineRunWorkflowTestCase):
    async def test_cancel_asks_the_open_child_to_stop(self) -> None:
        await self._start_child()
        response = await self.client.post(f'{self.step_url}/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        child = await self._child()
        assert child is not None
        self.assertTrue(child['cancel_requested'])

    async def test_cancel_without_a_child_is_not_an_error(self) -> None:
        response = await self.client.post(f'{self.step_url}/cancel')
        self.assertEqual(response.status_code, 204, response.text)

    async def test_cancel_leaves_a_closed_child_alone(self) -> None:
        await self._start_child()
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'succeeded'"
            " WHERE origin_kind = 'workflow' AND origin_id = %s",
            self.run_id,
        )
        response = await self.client.post(f'{self.step_url}/cancel')
        self.assertEqual(response.status_code, 204, response.text)
        child = await self._child()
        assert child is not None
        self.assertFalse(child['cancel_requested'])

    async def test_cancel_waits_for_a_child_run_being_written(self) -> None:
        key = f'{self.run_id}:go'
        async with self.runs.key_lock(self.org, key) as holder:
            cancel = asyncio.create_task(
                self.client.post(f'{self.step_url}/cancel')
            )
            await self._until_blocked_by(holder)
            await self._write_child(key)
        response = await cancel
        self.assertEqual(response.status_code, 204, response.text)
        child = await self._child()
        assert child is not None
        self.assertTrue(child['cancel_requested'])

    async def test_cancel_of_another_step_type_is_refused(self) -> None:
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET node_type = 'agent'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        response = await self.client.post(f'{self.step_url}/cancel')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_only_the_engine_can_cancel(self) -> None:
        await self._start_child()
        self._as_user()
        response = await self.client.post(f'{self.step_url}/cancel')
        self.assertEqual(response.status_code, 403, response.text)
        child = await self._child()
        assert child is not None
        self.assertFalse(child['cancel_requested'])


class OperatorRetryTestCase(EngineRunWorkflowTestCase):
    """An operator retry of a failed parent run reopens a cancelled
    ``run_workflow`` step with a new child run."""

    async def _fail_and_retry(self, first: dict[str, typing.Any]) -> None:
        """Fail the parent at an agent step, which cancels ``go`` and its
        child run, and retry the agent step."""
        await self._sql(
            'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
            " node_key, node_type, title, status) VALUES (%s, 'ask', 'ask',"
            " 'agent', 'Ask', 'failed')",
            self.run_id,
        )
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET status = 'cancelled',"
            " state = %s WHERE run_id = %s AND node_id = 'go'",
            pg_json.Jsonb(
                {'workflow': first['workflow'], 'run_id': first['run_id']}
            ),
            self.run_id,
        )
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'failed' WHERE id = %s",
            self.run_id,
        )
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'cancelled'"
            ' WHERE id = %s',
            first['run_id'],
        )
        self.assertTrue(
            await self.runs.retry_agent_step(
                uuid.UUID(self.run_id), 'ask', None, None
            )
        )

    async def _go(self) -> dict[str, typing.Any]:
        steps = await self.runs.steps(uuid.UUID(self.run_id))
        return next(s for s in steps if s['node_id'] == 'go')

    async def test_retry_clears_the_child_run_from_the_step(self) -> None:
        await self._fail_and_retry(await self._start_child())
        go = await self._go()
        self.assertEqual(go['status'], 'pending')
        self.assertNotIn('run_id', go['state'])

    async def test_reopened_step_starts_a_new_child_run(self) -> None:
        first = await self._start_child()
        await self._fail_and_retry(first)
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET status = 'running'"
            " WHERE run_id = %s AND node_id = 'go'",
            self.run_id,
        )
        second = await self._start_child()
        self.assertNotEqual(second['run_id'], first['run_id'])
        self.assertEqual(second['status'], 'queued')


class OrphanChildRunTestCase(EngineRunWorkflowTestCase):
    async def _start(self, step_input: dict[str, typing.Any]) -> None:
        await self._parent_run(step_input)
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 200, response.text)

    async def _swept(self) -> bool:
        await sweeper.cancel_orphan_child_runs(self.runs)
        child = await self._child()
        assert child is not None
        return bool(child['cancel_requested'])

    async def test_running_step_keeps_its_child(self) -> None:
        await self._start({'workflow': self.target, 'inputs': GOOD_INPUTS})
        self.assertFalse(await self._swept())

    async def test_ended_waiting_step_cancels_its_child(self) -> None:
        await self._start({'workflow': self.target, 'inputs': GOOD_INPUTS})
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET status = 'failed'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        self.assertTrue(await self._swept())

    async def test_closed_parent_cancels_the_child(self) -> None:
        await self._start(
            {'workflow': self.target, 'inputs': GOOD_INPUTS, 'wait': True}
        )
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'cancelled'"
            ' WHERE id = %s',
            self.run_id,
        )
        self.assertTrue(await self._swept())

    async def test_archived_parent_leaves_the_child_alone(self) -> None:
        await self._start({'workflow': self.target, 'inputs': GOOD_INPUTS})
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'cancelled',"
            ' log_archived_at = NOW() WHERE id = %s',
            self.run_id,
        )
        await self._sql(
            'DELETE FROM workflow_runtime.step_runs WHERE run_id = %s',
            self.run_id,
        )
        self.assertFalse(await self._swept())

    async def _archive_closed_parent(self) -> bool:
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'cancelled'"
            ' WHERE id = %s',
            self.run_id,
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT last_seq FROM workflow_runtime.runs WHERE id = %s',
                (self.run_id,),
            )
            row = await cursor.fetchone()
        assert row is not None
        return await self.runs.archive(uuid.UUID(self.run_id), row[0])

    async def test_open_waited_child_holds_the_parent_archive(self) -> None:
        await self._start({'workflow': self.target, 'inputs': GOOD_INPUTS})
        self.assertFalse(await self._archive_closed_parent())
        self.assertTrue(await self._swept())
        child = await self._child()
        assert child is not None
        await self._sql(
            "UPDATE workflow_runtime.runs SET status = 'cancelled'"
            ' WHERE id = %s',
            child['id'],
        )
        self.assertTrue(await self._archive_closed_parent())

    async def test_child_without_wait_does_not_hold_the_archive(
        self,
    ) -> None:
        await self._start(
            {'workflow': self.target, 'inputs': GOOD_INPUTS, 'wait': False}
        )
        self.assertTrue(await self._archive_closed_parent())

    async def test_child_of_an_earlier_attempt_is_cancelled(self) -> None:
        await self._start({'workflow': self.target, 'inputs': GOOD_INPUTS})
        await self._sql(
            'UPDATE workflow_runtime.step_runs SET task_attempt = 1'
            ' WHERE run_id = %s',
            self.run_id,
        )
        self.assertTrue(await self._swept())

    async def test_step_without_wait_keeps_its_child(self) -> None:
        await self._start(
            {'workflow': self.target, 'inputs': GOOD_INPUTS, 'wait': False}
        )
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET status = 'succeeded'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        self.assertFalse(await self._swept())


class ChildRunRedactionTestCase(EngineRunWorkflowTestCase):
    """A child run's payload can hold agent ticket content."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.child_id = (await self._start_child())['run_id']
        await self._sql(
            "UPDATE workflow_runtime.runs SET dedupe_key = 'dedupe'"
            ' WHERE id = %s',
            self.child_id,
        )
        await self._sql(
            'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
            ' node_key, node_type, title, status, input, output) VALUES'
            " (%s, 'start', 'start', 'manual', 'Start', 'succeeded', %s, %s)",
            self.child_id,
            pg_json.Jsonb(GOOD_INPUTS),
            pg_json.Jsonb(GOOD_INPUTS),
        )
        self._as_user()

    async def _child_run(self) -> dict[str, typing.Any]:
        response = await self.client.get(
            f'{self.base}/{self.target}/runs/{self.child_id}'
        )
        self.assertEqual(response.status_code, 200, response.text)
        return typing.cast(dict[str, typing.Any], response.json())

    async def test_caller_without_ticket_read_sees_no_content(self) -> None:
        run = await self._child_run()
        self.assertEqual(run['payload'], {})
        self.assertIsNone(run['dedupe_key'])
        self.assertEqual(
            [(step['input'], step['output']) for step in run['steps']],
            [(None, None)],
        )

    async def test_ticket_reader_sees_the_payload(self) -> None:
        user = await self.user_auth()
        reader = permissions.AuthContext(
            user=user.user,
            session_id='test-session',
            auth_method='jwt',
            permissions={*user.permissions, 'ticket:read'},
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: reader
        run = await self._child_run()
        self.assertEqual(run['payload'], GOOD_INPUTS)
        self.assertEqual(run['dedupe_key'], 'dedupe')


class ChildRunLinkTestCase(EngineRunWorkflowTestCase):
    """Run detail links a ``run_workflow`` step to its child run."""

    async def _steps(self) -> dict[str, typing.Any]:
        self._as_user()
        response = await self.client.get(
            f'{self.parent_url}/runs/{self.run_id}'
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {s['node_id']: s for s in response.json()['steps']}

    async def _set(self, column: str, value: typing.Any) -> None:
        await self._sql(
            f'UPDATE workflow_runtime.step_runs SET {column} = %s'
            ' WHERE run_id = %s',
            pg_json.Jsonb(value),
            self.run_id,
        )

    async def test_waiting_step_links_from_its_state(self) -> None:
        child = {'workflow': self.target, 'run_id': str(uuid.uuid4())}
        await self._set('state', child)
        self.assertEqual((await self._steps())['go']['child_run'], child)

    async def test_finished_step_links_from_its_output(self) -> None:
        child = {'workflow': self.target, 'run_id': str(uuid.uuid4())}
        await self._set('output', {**child, 'status': 'succeeded'})
        self.assertEqual((await self._steps())['go']['child_run'], child)

    async def test_state_wins_over_output(self) -> None:
        child = {'workflow': self.target, 'run_id': str(uuid.uuid4())}
        await self._set('state', child)
        await self._set(
            'output',
            {
                'workflow': self.target,
                'run_id': str(uuid.uuid4()),
                'status': 'succeeded',
            },
        )
        self.assertEqual((await self._steps())['go']['child_run'], child)

    async def test_step_without_a_child_has_no_link(self) -> None:
        self.assertIsNone((await self._steps())['go']['child_run'])

    async def test_other_steps_have_no_link(self) -> None:
        await self._set(
            'output', {'workflow': self.target, 'run_id': str(uuid.uuid4())}
        )
        await self._sql(
            "UPDATE workflow_runtime.step_runs SET node_type = 'agent'"
            ' WHERE run_id = %s',
            self.run_id,
        )
        self.assertIsNone((await self._steps())['go']['child_run'])


class CheckInputsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.trigger = wf.Node.model_validate(
            _node('start', 'manual', {'inputs': INPUTS})
        )

    def test_strings_stay_strings_without_convert(self) -> None:
        with self.assertRaises(manual.InvalidInputs) as raised:
            manual.check_inputs(
                self.trigger, {'count': '3', 'flag': 'true', 'name': 'web'}
            )
        self.assertEqual(
            raised.exception.errors,
            [
                "Input 'count' must be a number",
                "Input 'flag' must be a boolean",
            ],
        )

    def test_convert_parses_numbers_and_booleans(self) -> None:
        self.assertEqual(
            manual.check_inputs(
                self.trigger,
                {'count': '-4', 'flag': 'True', 'name': 'web'},
                convert=True,
            ),
            {'count': -4, 'flag': True, 'name': 'web'},
        )

    def test_convert_parses_fractions_and_exponents(self) -> None:
        for value, number in (('.5', 0.5), ('+2', 2), ('1e3', 1000.0)):
            with self.subTest(value=value):
                self.assertEqual(
                    manual.check_inputs(
                        self.trigger,
                        {'count': value, 'flag': True, 'name': 'web'},
                        convert=True,
                    )['count'],
                    number,
                )

    def test_convert_refuses_what_does_not_parse(self) -> None:
        for value in (
            'nan',
            'inf',
            'three',
            '',
            ' 3',
            '3 ',
            '3\n',
            '1_000',
            '\u0663',
            '\uff13',
            '+',
            '.',
            'e5',
            '1e',
            '0x10',
            '1e999',
        ):
            with (
                self.subTest(value=value),
                self.assertRaises(manual.InvalidInputs),
            ):
                manual.check_inputs(
                    self.trigger,
                    {'count': value, 'flag': True, 'name': 'web'},
                    convert=True,
                )

    def test_convert_refuses_booleans_with_whitespace(self) -> None:
        for value in (' true', 'false\n'):
            with (
                self.subTest(value=value),
                self.assertRaises(manual.InvalidInputs),
            ):
                manual.check_inputs(
                    self.trigger,
                    {'count': 1, 'flag': value, 'name': 'web'},
                    convert=True,
                )

    def test_convert_refuses_a_boolean_for_a_number(self) -> None:
        with self.assertRaises(manual.InvalidInputs):
            manual.check_inputs(
                self.trigger,
                {'count': True, 'flag': True, 'name': 'web'},
                convert=True,
            )

    def test_convert_does_not_make_a_string_of_a_number(self) -> None:
        with self.assertRaises(manual.InvalidInputs):
            manual.check_inputs(
                self.trigger,
                {'count': 1, 'flag': True, 'name': 7},
                convert=True,
            )
