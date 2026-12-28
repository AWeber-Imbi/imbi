"""Tests for schedule and webhook triggers in imbi-api (ADR 0021).

Activation and pause write the desired trigger bindings; the run
endpoint takes runs from the scheduler and the gateway. The reconciler
that syncs the bindings is tested in ``apps/workflows``.
"""

import asyncio
import typing
import uuid

import httpx

from apps.api.tests.endpoints import test_workflow_runs as base
from imbi.api import models, workflows
from imbi.api.auth import organizations, permissions

#: What activation needs on top of ``base.PERMISSIONS``: the trigger
#: types require the permissions of the objects they make.
TRIGGER_PERMISSIONS = frozenset({'scheduled_task:create', 'webhook:update'})


def _graph(webhook_id: str | None) -> dict[str, typing.Any]:
    nodes = [
        base._node('tick', 'schedule', {'cron': '0 9 * * *'}),
        base._node('pause', 'wait', {'duration': '1m'}),
    ]
    edges = [{'source': 'tick', 'port': 0, 'target': 'pause'}]
    if webhook_id:
        nodes.append(base._node('hook', 'webhook', {'webhook_id': webhook_id}))
        edges.append({'source': 'hook', 'port': 0, 'target': 'pause'})
    return {'nodes': nodes, 'edges': edges}


def _service(slug: str) -> permissions.AuthContext:
    return permissions.AuthContext(
        service_account=models.ServiceAccount(slug=slug, display_name=slug),
        auth_method='client_credentials',
        permissions={'workflow:run'},
    )


class TriggerTestCase(base.WorkflowRunTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.webhook = f'wh-{self.org}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (w:Webhook {{id: {webhook}, slug: {webhook},
                                name: 'Hook'}})
            CREATE (w)-[:BELONGS_TO]->(o)
            RETURN w.id AS id
            """,
            {'org': self.org, 'webhook': self.webhook},
            ['id'],
        )
        self.addAsyncCleanup(self._drop_webhook)
        overrides = self.test_app.dependency_overrides
        person = await overrides[permissions.get_current_user]()
        person.permissions |= TRIGGER_PERMISSIONS
        self.person = person
        overrides[permissions.get_current_user] = lambda: person
        response = await self.client.post(
            self.base + '/',
            json={
                'name': 'Nightly',
                'owner_team_slug': self.team,
                'graph': _graph(self.webhook),
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.url = f'{self.base}/nightly'
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.workflow = response.json()
        self.addAsyncCleanup(self._drop_bindings)
        self.user_auth = self.test_app.dependency_overrides[
            permissions.get_current_user
        ]

    async def _drop_webhook(self) -> None:
        await self.graph.execute(
            'MATCH (w:Webhook {{id: {webhook}}}) DETACH DELETE w'
            ' RETURN 1 AS ok',
            {'webhook': self.webhook},
            ['ok'],
        )

    async def _drop_bindings(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.trigger_bindings'
                ' WHERE organization_id = %s',
                (self.org,),
            )

    def _as(self, slug: str) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: _service(slug)
        overrides[organizations.member_org_id] = lambda: self.org

    async def _bindings(self) -> dict[str, dict[str, typing.Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT node_id, enabled, removed, sync_state'
                ' FROM workflows.trigger_bindings WHERE organization_id = %s',
                (self.org,),
            )
            return {
                row[0]: {
                    'enabled': row[1],
                    'removed': row[2],
                    'sync_state': row[3],
                }
                for row in await cur.fetchall()
            }

    async def _sync(self, node_id: str, target_id: str | None) -> str:
        """Record a binding as the reconciler does after a sync.

        Return the binding id.
        """
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE workflows.trigger_bindings SET sync_state = 'synced',"
                ' target_id = %s WHERE organization_id = %s AND node_id = %s'
                ' RETURNING id',
                (target_id, self.org, node_id),
            )
            row = await cur.fetchone()
        assert row is not None
        return str(row[0])

    async def _run_count(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT COUNT(*) FROM workflow_runtime.runs'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cur.fetchone()
            return row[0] if row else 0


class BindingTestCase(TriggerTestCase):
    async def test_activation_pause_and_delete_write_bindings(self) -> None:
        self.assertEqual(
            [
                (b['node_id'], b['type'], b['enabled'], b['sync_state'])
                for b in self.workflow['bindings']
            ],
            [
                ('hook', 'webhook', True, 'pending'),
                ('tick', 'schedule', True, 'pending'),
            ],
        )

        response = await self.client.post(f'{self.url}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [b['enabled'] for b in response.json()['bindings']],
            [False, False],
        )

        # A new version without the webhook trigger.
        response = await self.client.put(
            self.url,
            json={
                'name': 'Nightly',
                'owner_team_slug': self.team,
                'graph': _graph(None),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self._sync('tick', 'task-1')
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [
                (b['node_id'], b['enabled'], b['sync_state'], b['target_id'])
                for b in response.json()['bindings']
            ],
            [('tick', True, 'pending', 'task-1')],
        )
        self.assertTrue((await self._bindings())['hook']['removed'])

        response = await self.client.delete(self.url)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(
            {k: v['removed'] for k, v in (await self._bindings()).items()},
            {'hook': True, 'tick': True},
        )


class ScheduleRunTestCase(TriggerTestCase):
    def _post(
        self, task: str = 'task-1', key: str = 'run-1', trigger: str = 'tick'
    ) -> typing.Awaitable[httpx.Response]:
        return self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': trigger,
                'payload': {'fired_at': '2026-10-12T09:00:00Z'},
            },
            headers={'X-Imbi-Scheduled-Task': task, 'Idempotency-Key': key},
        )

    async def test_one_firing_one_run_and_redelivery_none(self) -> None:
        await self._sync('tick', 'task-1')
        self._as('imbi-scheduler')
        response = await self._post()
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['origin_kind'], 'schedule')
        self.assertEqual(run['origin_id'], 'task-1')
        self.assertEqual(
            run['origin'],
            {'kind': 'schedule', 'scheduled_task_id': 'task-1'},
        )
        self.assertEqual(run['trigger_node_id'], 'tick')
        self.assertEqual(run['payload'], {'fired_at': '2026-10-12T09:00:00Z'})

        # A retry of the same scheduler run.
        response = await self._post()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 1)

        # The next firing.
        response = await self._post(key='run-2')
        self.assertNotEqual(response.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 2)

    async def test_schedule_run_needs_an_idempotency_key(self) -> None:
        await self._sync('tick', 'task-1')
        self._as('imbi-scheduler')
        for key in (None, ''):
            with self.subTest(key=key):
                headers = {'X-Imbi-Scheduled-Task': 'task-1'}
                if key is not None:
                    headers['Idempotency-Key'] = key
                response = await self.client.post(
                    f'{self.url}/runs',
                    json={'trigger': 'tick', 'payload': {}},
                    headers=headers,
                )
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_only_the_binding_task_starts_runs(self) -> None:
        self._as('imbi-scheduler')
        # Not synced yet: the binding records no task.
        response = await self._post()
        self.assertEqual(response.status_code, 403, response.text)
        await self._sync('tick', 'task-1')
        response = await self._post(task='someone-elses-task')
        self.assertEqual(response.status_code, 403, response.text)
        response = await self._post(trigger='hook')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_binding_that_is_not_synced_is_refused(self) -> None:
        await self._sync('tick', 'task-1')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflows.trigger_bindings SET sync_state = 'failed'"
                " WHERE organization_id = %s AND node_id = 'tick'",
                (self.org,),
            )
        self._as('imbi-scheduler')
        response = await self._post()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_paused_workflow_starts_no_run(self) -> None:
        await self._sync('tick', 'task-1')
        response = await self.client.post(f'{self.url}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        self._as('imbi-scheduler')
        response = await self._post()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._run_count(), 0)


class WebhookRunTestCase(TriggerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.binding = await self._sync('hook', self.webhook)

    def _post(
        self,
        delivery: str = 'd-1',
        webhook: str | None = None,
        binding: str | None = None,
        project: str | None = None,
        actor: str | None = None,
    ) -> typing.Awaitable[httpx.Response]:
        return self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'hook',
                'binding': binding or self.binding,
                'payload': {'payload': {'a': 1}},
                'project_id': project,
                'actor': actor,
            },
            headers={
                'X-Imbi-Webhook': webhook or self.webhook,
                'X-Imbi-Delivery': delivery,
            },
        )

    async def test_one_delivery_one_run_and_redelivery_none(self) -> None:
        self._as('imbi-gateway')
        response = await self._post()
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['origin_kind'], 'webhook')
        self.assertEqual(run['origin_id'], self.webhook)
        self.assertEqual(
            run['origin'],
            {
                'kind': 'webhook',
                'webhook_id': self.webhook,
                'delivery_id': 'd-1',
            },
        )
        self.assertEqual(run['payload'], {'payload': {'a': 1}})

        response = await self._post()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 1)

        response = await self._post(delivery='d-2')
        self.assertNotEqual(response.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 2)

    async def test_actor_goes_in_the_origin(self) -> None:
        self._as('imbi-gateway')
        response = await self._post(actor='dev@example.com')
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['origin']['user'], 'dev@example.com')

    async def test_each_matched_project_gets_one_run(self) -> None:
        self._as('imbi-gateway')
        runs = []
        for project in ('p-1', 'p-2', 'p-1'):
            response = await self._post(project=project)
            self.assertEqual(response.status_code, 202, response.text)
            runs.append(response.json())
        self.assertEqual(runs[0]['id'], runs[2]['id'])
        self.assertNotEqual(runs[0]['id'], runs[1]['id'])
        self.assertEqual(await self._run_count(), 2)
        self.assertEqual(runs[1]['origin']['project_id'], 'p-2')
        self.assertEqual(
            runs[1]['payload'], {'payload': {'a': 1}, 'project': 'p-2'}
        )

    async def test_other_webhook_is_refused(self) -> None:
        self._as('imbi-gateway')
        response = await self._post(webhook='wh-other')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_rule_that_a_person_made_is_refused(self) -> None:
        """A start_workflow rule must name the trigger's synced binding.

        Someone with ``webhook:update`` can add a rule to the webhook,
        but it does not carry the binding id that imbi-workflows wrote.
        """
        self._as('imbi-gateway')
        response = await self.client.post(
            f'{self.url}/runs',
            json={'trigger': 'hook', 'payload': {'payload': {'a': 1}}},
            headers={'X-Imbi-Webhook': self.webhook, 'X-Imbi-Delivery': 'd'},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'origin_forbidden'
        )
        response = await self._post(binding=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_binding_that_is_not_synced_is_refused(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflows.trigger_bindings SET sync_state = 'pending'"
                ' WHERE id = %s',
                (self.binding,),
            )
        self._as('imbi-gateway')
        response = await self._post()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_paused_workflow_starts_no_run(self) -> None:
        response = await self.client.post(f'{self.url}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        self._as('imbi-gateway')
        response = await self._post()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_one_per_key_on_a_nested_payload_field(self) -> None:
        response = await self.client.put(
            self.url,
            json={
                'name': 'Nightly',
                'owner_team_slug': self.team,
                'graph': {
                    'nodes': [
                        base._node(
                            'hook', 'webhook', {'webhook_id': self.webhook}
                        ),
                        base._node('pause', 'wait', {'duration': '1m'}),
                    ],
                    'edges': [
                        {'source': 'hook', 'port': 0, 'target': 'pause'}
                    ],
                },
                'settings': {
                    'concurrency_mode': 'one_per_key',
                    'concurrency_key': '{{ trigger.payload.repo.name }}',
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        binding = await self._sync('hook', self.webhook)
        self._as('imbi-gateway')
        response = await self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'hook',
                'binding': binding,
                'payload': {'payload': {'repo': {'name': 'imbi'}}},
            },
            headers={'X-Imbi-Webhook': self.webhook, 'X-Imbi-Delivery': 'd'},
        )
        self.assertEqual(response.status_code, 202, response.text)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT concurrency_key FROM workflow_runtime.runs'
                ' WHERE id = %s',
                (response.json()['id'],),
            )
            self.assertEqual(await cur.fetchone(), ('imbi',))

        response = await self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'hook',
                'binding': binding,
                'payload': {'payload': {'repo': {}}},
            },
            headers={'X-Imbi-Webhook': self.webhook, 'X-Imbi-Delivery': 'e'},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'], {'error': 'concurrency_key_missing'}
        )


#: Repository and head commit of a GitHub ``workflow_run`` delivery.
DEDUPE_KEY = (
    '{{ trigger.payload.repository.full_name }}:'
    '{{ trigger.payload.workflow_run.head_sha }}'
)
WINDOW = 14 * 86400


class DedupeTestCase(TriggerTestCase):
    """A webhook run whose dedupe key repeats an earlier run is skipped."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        response = await self.client.put(
            self.url,
            json={
                'name': 'Nightly',
                'owner_team_slug': self.team,
                'graph': {
                    'nodes': [
                        base._node(
                            'hook', 'webhook', {'webhook_id': self.webhook}
                        ),
                        base._node('pause', 'wait', {'duration': '1m'}),
                    ],
                    'edges': [
                        {'source': 'hook', 'port': 0, 'target': 'pause'}
                    ],
                },
                'settings': {
                    'dedupe_key': DEDUPE_KEY,
                    'dedupe_window_seconds': WINDOW,
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.binding = await self._sync('hook', self.webhook)
        row = await self.store.get(self.org, 'nightly')
        assert row is not None
        self.workflow_id: uuid.UUID = row['id']
        self.version: int = row['active_version']

    async def _deliver(
        self,
        delivery: str,
        sha: str | None = 'abc123',
        project: str | None = None,
    ) -> dict[str, typing.Any]:
        self._as('imbi-gateway')
        run: dict[str, typing.Any] = {'repository': {'full_name': 'octo/a'}}
        if sha is not None:
            run['workflow_run'] = {'head_sha': sha}
        response = await self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'hook',
                'binding': self.binding,
                'payload': {'payload': run},
                'project_id': project,
            },
            headers={
                'X-Imbi-Webhook': self.webhook,
                'X-Imbi-Delivery': delivery,
            },
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    async def _set(self, run_id: str, assignments: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                f'UPDATE workflow_runtime.runs SET {assignments}'
                ' WHERE id = %s',
                (run_id,),
            )

    async def test_repeat_is_skipped_and_points_at_the_first(self) -> None:
        first = await self._deliver('d-1')
        self.assertEqual(first['status'], 'queued')
        self.assertEqual(first['dedupe_key'], 'octo/a:abc123')
        self.assertIsNone(first['duplicate_of'])

        repeat = await self._deliver('d-2')
        self.assertEqual(repeat['status'], 'skipped')
        self.assertEqual(repeat['duplicate_of'], first['id'])
        self.assertEqual(repeat['dedupe_key'], 'octo/a:abc123')
        self.assertIsNotNone(repeat['closed_at'])
        self.assertIsNone(repeat['started_at'])

        # A redelivery of the skipped delivery returns the skipped run.
        again = await self._deliver('d-2')
        self.assertEqual(again['id'], repeat['id'])

        other = await self._deliver('d-3', sha='def456')
        self.assertEqual(other['status'], 'queued')
        self.assertEqual(await self._run_count(), 3)

        self._as_person()
        response = await self.client.get(f'{self.url}/runs/{repeat["id"]}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['duplicate_of'], first['id'])
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT type, payload FROM workflow_runtime.run_events'
                ' WHERE run_id = %s ORDER BY seq',
                (repeat['id'],),
            )
            events = await cur.fetchall()
        self.assertEqual(
            [e[0] for e in events], ['run.created', 'run.skipped']
        )
        self.assertEqual(events[1][1], {'duplicate_of': first['id']})

    def _as_person(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.user_auth
        overrides.pop(organizations.member_org_id, None)

    async def test_window_boundary(self) -> None:
        first = await self._deliver('d-1')
        await self._set(
            first['id'],
            f"created_at = NOW() - INTERVAL '{WINDOW + 60} seconds'",
        )
        outside = await self._deliver('d-2')
        self.assertEqual(outside['status'], 'queued')
        await self._set(
            outside['id'],
            f"created_at = NOW() - INTERVAL '{WINDOW - 60} seconds'",
        )
        inside = await self._deliver('d-3')
        self.assertEqual(inside['status'], 'skipped')
        self.assertEqual(inside['duplicate_of'], outside['id'])

    async def test_runs_that_never_ran_do_not_count(self) -> None:
        first = await self._deliver('d-1')
        await self._set(first['id'], "status = 'cancelled'")
        second = await self._deliver('d-2')
        self.assertEqual(second['status'], 'queued')
        # Cancelled after it started: it ran, so it counts.
        await self._set(
            second['id'], "status = 'cancelled', started_at = NOW()"
        )
        third = await self._deliver('d-3')
        self.assertEqual(third['duplicate_of'], second['id'])
        for status in ('succeeded', 'running', 'queued'):
            with self.subTest(status=status):
                await self._set(second['id'], f"status = '{status}'")
                run = await self._deliver(f'd-{status}')
                self.assertEqual(run['status'], 'skipped')
                self.assertEqual(run['duplicate_of'], second['id'])

    async def test_failed_run_is_retried(self) -> None:
        for status in ('failed', 'timed_out'):
            with self.subTest(status=status):
                first = await self._deliver(f'{status}-1', sha=status)
                await self._set(
                    first['id'],
                    f"status = '{status}', started_at = NOW(),"
                    ' closed_at = NOW()',
                )
                retry = await self._deliver(f'{status}-2', sha=status)
                self.assertEqual(retry['status'], 'queued')
                self.assertIsNone(retry['duplicate_of'])
                # The retry counts: the next repeat is skipped.
                repeat = await self._deliver(f'{status}-3', sha=status)
                self.assertEqual(repeat['duplicate_of'], retry['id'])

    async def test_skipped_run_does_not_extend_the_window(self) -> None:
        first = await self._deliver('d-1')
        skipped = await self._deliver('d-2')
        self.assertEqual(skipped['status'], 'skipped')
        await self._set(
            first['id'],
            f"created_at = NOW() - INTERVAL '{WINDOW + 60} seconds'",
        )
        self.assertEqual((await self._deliver('d-3'))['status'], 'queued')

    async def test_each_project_dedupes_on_its_own(self) -> None:
        # One delivery matches two projects: each gets a run.
        first = {p: await self._deliver('d-1', project=p) for p in 'ab'}
        self.assertEqual(
            [r['status'] for r in first.values()], ['queued', 'queued']
        )
        for project, run in first.items():
            with self.subTest(project=project):
                repeat = await self._deliver('d-2', project=project)
                self.assertEqual(repeat['status'], 'skipped')
                self.assertEqual(repeat['duplicate_of'], run['id'])
        # A project with no run of the key yet runs.
        other = await self._deliver('d-2', project='c')
        self.assertEqual(other['status'], 'queued')
        # A run with no project matches a run of any project.
        bare = await self._deliver('d-3')
        self.assertEqual(bare['status'], 'skipped')
        self.assertEqual(bare['duplicate_of'], other['id'])

    async def test_payload_without_the_key_runs(self) -> None:
        for delivery in ('d-1', 'd-2'):
            run = await self._deliver(delivery, sha=None)
            self.assertEqual(run['status'], 'queued')
            self.assertIsNone(run['dedupe_key'])

    async def test_no_window_skips_forever(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions'
                " SET settings = settings - 'dedupe_window_seconds'"
                ' WHERE workflow_id = %s',
                (self.workflow_id,),
            )
        first = await self._deliver('d-1')
        await self._set(
            first['id'], "created_at = NOW() - INTERVAL '3650 days'"
        )
        self.assertEqual((await self._deliver('d-2'))['status'], 'skipped')

    async def test_window_beyond_int4(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions'
                ' SET settings = jsonb_set('
                "   settings, '{dedupe_window_seconds}', %s::jsonb)"
                ' WHERE workflow_id = %s',
                (str(2**31 + 1), self.workflow_id),
            )
        self.assertEqual((await self._deliver('d-1'))['status'], 'queued')
        self.assertEqual((await self._deliver('d-2'))['status'], 'skipped')

    async def test_concurrent_deliveries_start_one_run(self) -> None:
        def new_run(delivery: str) -> workflows.NewRun:
            return workflows.NewRun(
                organization_id=self.org,
                workflow_id=self.workflow_id,
                version=self.version,
                trigger_node_id='hook',
                origin_kind='webhook',
                origin_id=self.webhook,
                origin={},
                idempotency_key=delivery,
                payload={},
                concurrency_key=None,
                activated_by=self.email,
                dedupe_key='octo/a:abc123',
                dedupe_window_seconds=WINDOW,
                skip_duplicate=True,
            )

        made = await asyncio.gather(
            *(self.runs.create(new_run(f'd-{i}')) for i in range(6))
        )
        statuses = sorted(row['status'] for row, _ in made)
        self.assertEqual(statuses, ['queued'] + ['skipped'] * 5)
        queued = next(row for row, _ in made if row['status'] == 'queued')
        self.assertEqual(
            {row['duplicate_of'] for row, _ in made} - {None}, {queued['id']}
        )


class ActivationPermissionTestCase(TriggerTestCase):
    """The activator needs the permissions of the objects that the
    trigger types make: a scheduler task and a gateway rule."""

    async def test_activator_needs_the_trigger_permissions(self) -> None:
        overrides = self.test_app.dependency_overrides
        person = self.person
        for missing in sorted(TRIGGER_PERMISSIONS):
            with self.subTest(missing=missing):
                lacking = person.model_copy(
                    update={'permissions': person.permissions - {missing}}
                )
                overrides[permissions.get_current_user] = lambda c=lacking: c
                response = await self.client.post(f'{self.url}/activate')
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail'],
                    {'error': 'missing_permissions', 'permissions': [missing]},
                )


class OriginTestCase(TriggerTestCase):
    async def test_person_cannot_name_an_origin(self) -> None:
        response = await self.client.post(
            f'{self.url}/runs',
            json={'trigger': 'hook'},
            headers={
                'X-Imbi-Webhook': self.webhook,
                'X-Imbi-Delivery': 'd-1',
            },
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_other_service_account_cannot_start_a_schedule(
        self,
    ) -> None:
        # Another service account starts only a manual trigger.
        self._as('imbi-workflows')
        response = await self.client.post(
            f'{self.url}/runs', json={'trigger': 'tick'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        for header in (
            'X-Imbi-Scheduled-Task',
            'X-Imbi-Scheduled-Task-Accountable',
            'X-Imbi-Scheduled-Task-Org',
        ):
            with self.subTest(header=header):
                response = await self.client.post(
                    f'{self.url}/runs',
                    json={'trigger': 'tick'},
                    headers={header: 'value-1'},
                )
                self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._run_count(), 0)


class SlackMessageRunTestCase(TriggerTestCase):
    """imbi-slackbot starts a run of the binding that a message matched."""

    CHANNEL = 'C0123456789'

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.graph_json = {
            'nodes': [
                base._node('said', 'slack_message', {'pattern': 'help'}),
                base._node('pause', 'wait', {'duration': '1m'}),
            ],
            'edges': [{'source': 'said', 'port': 0, 'target': 'pause'}],
        }
        response = await self.client.post(
            self.base + '/',
            json={
                'name': 'Said',
                'owner_team_slug': self.team,
                'graph': self.graph_json,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.url = f'{self.base}/said'
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.binding = await self._sync('said', None)

    def _post(
        self, ts: str = '1700000000.000100', **changes: typing.Any
    ) -> typing.Awaitable[httpx.Response]:
        message = f'{self.CHANNEL}:{ts}'
        return self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'said',
                'binding': self.binding,
                'payload': {'text': 'help', 'ts': ts},
                **changes,
            },
            headers={
                'X-Imbi-Slack-Message': message,
                'Idempotency-Key': f'{message}:{self.binding}',
            },
        )

    async def test_one_message_one_run(self) -> None:
        self._as('imbi-slackbot')
        response = await self._post()
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['origin_kind'], 'slack_message')
        self.assertEqual(run['origin_id'], self.CHANNEL)
        self.assertEqual(
            run['origin'],
            {
                'kind': 'slack_message',
                'channel': self.CHANNEL,
                'ts': '1700000000.000100',
            },
        )
        self.assertEqual(run['payload']['text'], 'help')
        self.assertEqual((await self._post()).json()['id'], run['id'])
        other = await self._post(ts='1700000001.000100')
        self.assertNotEqual(other.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 2)

    async def test_only_the_slackbot_and_its_binding(self) -> None:
        # A person, and another service account, cannot name the origin.
        self.assertEqual((await self._post()).status_code, 403)
        for slug in ('imbi-gateway', 'someone'):
            self._as(slug)
            self.assertIn((await self._post()).status_code, (403, 422))
        self._as('imbi-slackbot')
        response = await self._post(binding=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 403, response.text)
        response = await self._post(ts='nope')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.post(f'{self.url}/runs', json={})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self._run_count(), 0)

    async def test_only_the_activator_that_the_bot_checked(self) -> None:
        workflow = (await self.client.get(self.url)).json()
        self._as('imbi-slackbot')
        response = await self._post(activated_by='before@example.com')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self._run_count(), 0)
        response = await self._post(activated_by=workflow['activated_by'])
        self.assertEqual(response.status_code, 202, response.text)

    async def test_a_paused_workflow_is_refused(self) -> None:
        response = await self.client.post(f'{self.url}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        self._as('imbi-slackbot')
        self.assertEqual((await self._post()).status_code, 409)


class SlackReactionRunTestCase(TriggerTestCase):
    """imbi-slackbot starts a run of the binding that a reaction
    matched."""

    MESSAGE = 'C0123456789:1700000000.000100'

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.graph_json = {
            'nodes': [
                base._node(
                    'reacted', 'slack_reaction', {'reactions': ['ticket']}
                ),
                base._node('pause', 'wait', {'duration': '1m'}),
            ],
            'edges': [{'source': 'reacted', 'port': 0, 'target': 'pause'}],
        }
        response = await self.client.post(
            self.base + '/',
            json={
                'name': 'Reacted',
                'owner_team_slug': self.team,
                'graph': self.graph_json,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.url = f'{self.base}/reacted'
        response = await self.client.post(f'{self.url}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.binding = await self._sync('reacted', None)

    def _post(
        self, *headers: str, **changes: typing.Any
    ) -> typing.Awaitable[httpx.Response]:
        return self.client.post(
            f'{self.url}/runs',
            json={
                'trigger': 'reacted',
                'binding': self.binding,
                'payload': {'text': 'help', 'reaction': 'ticket'},
                **changes,
            },
            headers={
                **dict.fromkeys(
                    headers or ('X-Imbi-Slack-Reaction',), self.MESSAGE
                ),
                'Idempotency-Key': f'{self.MESSAGE}:{self.binding}',
            },
        )

    async def test_one_message_one_run_of_the_first_reactor(self) -> None:
        self._as('imbi-slackbot')
        response = await self._post(actor='dev@example.com')
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()
        self.assertEqual(run['origin_kind'], 'slack_reaction')
        self.assertEqual(
            run['origin'],
            {
                'kind': 'slack_reaction',
                'channel': 'C0123456789',
                'ts': '1700000000.000100',
                'user': 'dev@example.com',
            },
        )
        again = await self._post(actor='other@example.com')
        self.assertEqual(again.json()['id'], run['id'])
        self.assertEqual(await self._run_count(), 1)

    async def test_refused(self) -> None:
        # A person cannot name the origin.
        self.assertEqual((await self._post()).status_code, 403)
        self._as('imbi-slackbot')
        # The trigger is not a message trigger.
        response = await self._post('X-Imbi-Slack-Message')
        self.assertEqual(response.status_code, 409, response.text)
        response = await self._post(
            'X-Imbi-Slack-Message', 'X-Imbi-Slack-Reaction'
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self._post(binding=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._run_count(), 0)
