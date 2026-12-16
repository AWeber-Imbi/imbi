"""Tests for the trigger reconciler (ADR 0021, Triggers).

These run against the live Postgres and graph that ``root:services``
boots. imbi-scheduler is a fake behind ``httpx.MockTransport``.
"""

import asyncio
import contextlib
import json
import types
import typing
import unittest
import uuid
from unittest import mock

import httpx

from imbi.api import workflows
from imbi.common import graph
from imbi.workflows import bindings, executors, settings, store


class FakeScheduler:
    """imbi-scheduler's task routes, and imbi-api's token route."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, typing.Any]] = {}
        #: ``(method, slug)`` of each task call.
        self.calls: list[tuple[str, str]] = []
        #: The status to answer every task call with, for a failure.
        self.fail: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith('/auth/token'):
            return httpx.Response(
                200, json={'access_token': 'token', 'expires_in': 900}
            )
        slug = path.rsplit('/', 1)[1]
        if request.method == 'POST':
            slug = json.loads(request.content)['slug']
        self.calls.append((request.method, slug))
        if self.fail:
            return httpx.Response(self.fail, json={'detail': 'down'})
        task = self.tasks.get(slug)
        match request.method:
            case 'POST':
                body = json.loads(request.content)
                task = self.tasks[slug] = {
                    **body,
                    'id': str(uuid.uuid4()),
                }
                return httpx.Response(201, json=task)
            case _ if task is None:
                return httpx.Response(404, json={'detail': 'not found'})
            case 'GET':
                return httpx.Response(200, json=task)
            case 'PATCH':
                for op in json.loads(request.content):
                    task[op['path'][1:]] = op['value']
                return httpx.Response(200, json=task)
            case _:
                del self.tasks[slug]
                return httpx.Response(204)


def _node(
    node_id: str, step: str, params: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id,
        'position': {'x': 0, 'y': 0},
        'params': params,
    }


class ReconcilerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org = f'wfb-{suffix}'
        self.webhook = f'wh-{suffix}'
        self.slug = f'wf-{suffix}'
        await graph.initialize()
        await workflows.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.definitions = workflows.WorkflowStore(self.pool)
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (w:Webhook {{id: {webhook}, slug: {webhook},
                                name: 'Hook'}})
            CREATE (w)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {'org': self.org, 'webhook': self.webhook},
            ['id'],
        )
        await self.definitions.create(
            self.org,
            self.slug,
            workflows.Definition(
                name='Nightly',
                description='',
                owner_team_id='team',
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author='ops@example.com',
            ),
        )
        self.scheduler = FakeScheduler()
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.scheduler)
        )
        config = settings.Workflows(
            sa_client_id='client',
            sa_client_secret='secret',
            api_url='http://api',
            scheduler_url='http://scheduler/api',
        )
        self.reconciler = bindings.Reconciler(
            self.pool,
            self.http,
            executors.Executors(
                executors.Api(self.http, config),
                self.graph,
                config,
                store.Store(self.pool, 'worker-a', self.org),
            ),
            config,
            self.org,
        )

    async def _cleanup(self) -> None:
        await self.http.aclose()
        await self.graph.execute(
            """
            MATCH (r:WebhookRule)-[:ACTIONS]->(:Webhook {{id: {webhook}}})
            DETACH DELETE r
            RETURN 1 AS ok
            """,
            {'webhook': self.webhook},
            ['ok'],
        )
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {'ids': [self.org, self.webhook]},
            ['ok'],
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.trigger_bindings'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE organization_id = %s',
                (self.org,),
            )
        await self.pool.close()
        await self.graph.close()

    async def _activate(self, *triggers: workflows.Trigger) -> None:
        await self.definitions.activate(
            self.org, self.slug, 1, 'ops@example.com', list(triggers)
        )

    async def _bindings(self) -> list[dict[str, typing.Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT id, node_id, sync_state, error, target_id'
                ' FROM workflows.trigger_bindings'
                ' WHERE organization_id = %s ORDER BY node_id',
                (self.org,),
            )
            names = [c.name for c in cur.description or []]
            return [
                dict(zip(names, r, strict=True)) for r in await cur.fetchall()
            ]

    async def _rules(self) -> list[dict[str, typing.Any]]:
        records = await self.graph.execute(
            """
            MATCH (r:WebhookRule)-[:ACTIONS]->(:Webhook {{id: {webhook}}})
            RETURN r.handler AS handler, r.handler_config AS config,
                   r.filter_expression AS filter
            """,
            {'webhook': self.webhook},
            ['handler', 'config', 'filter'],
        )
        return [
            {k: graph.parse_agtype(v) for k, v in r.items()} for r in records
        ]


class ScheduleTestCase(ReconcilerTestCase):
    trigger = workflows.Trigger('tick', 'schedule', {'cron': '0 9 * * *'})

    async def test_activation_pause_and_delete(self) -> None:
        await self._activate(self.trigger)
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        slug = f'workflow-{binding["id"]}'
        task = self.scheduler.tasks[slug]
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertEqual(binding['target_id'], task['id'])
        self.assertEqual(task['organization'], self.org)
        self.assertTrue(task['enabled'])
        self.assertEqual(task['trigger']['expression'], '0 9 * * *')
        self.assertEqual(task['identity']['subject'], 'imbi-scheduler')
        self.assertEqual(
            task['target'],
            {
                'kind': 'api',
                'method': 'POST',
                'path': f'/workflows/{self.slug}/runs',
                'query': {},
                'body': {
                    'trigger': 'tick',
                    'payload': {'fired_at': '{{ run.fired_at }}'},
                },
            },
        )

        # A task that matches is left alone.
        self.scheduler.calls.clear()
        await self.reconciler.reconcile()
        self.assertEqual(
            [c for c in self.scheduler.calls if c[1] == slug], [('GET', slug)]
        )

        await self.definitions.pause(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertFalse(self.scheduler.tasks[slug]['enabled'])
        self.assertEqual((await self._bindings())[0]['sync_state'], 'synced')

        await self.definitions.delete(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertNotIn(slug, self.scheduler.tasks)
        self.assertEqual(await self._bindings(), [])

    async def test_scheduler_failure_leaves_nothing_half_made(self) -> None:
        await self._activate(self.trigger)
        self.scheduler.fail = 500
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'failed')
        self.assertIn('imbi-scheduler returned 500', binding['error'])
        self.assertIsNone(binding['target_id'])
        slug = f'workflow-{binding["id"]}'
        self.assertNotIn(slug, self.scheduler.tasks)
        row = await self.definitions.get(self.org, self.slug)
        assert row is not None
        self.assertEqual(row['status'], 'active')

        # The next pass syncs it.
        self.scheduler.fail = None
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertIsNone(binding['error'])
        self.assertIn(slug, self.scheduler.tasks)

    async def test_change_during_a_pass_stays_pending(self) -> None:
        await self._activate(self.trigger)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT * FROM workflows.trigger_bindings'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            names = [c.name for c in cur.description or []]
            row = dict(zip(names, await cur.fetchone() or (), strict=True))
        await self.definitions.pause(self.org, self.slug)
        async with self.pool.connection() as conn:
            await self.reconciler._record(conn, row, 'task', None)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((await self._bindings())[0]['sync_state'], 'pending')

    async def test_stale_pass_does_not_make_a_removed_task(self) -> None:
        # WFL-5: imbi-api removes the binding, and a second replica
        # syncs it, while the first replica's pass holds the binding as
        # it read it.
        await self._activate(self.trigger)
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        slug = f'workflow-{binding["id"]}'
        first = bindings.Reconciler(
            self.pool,
            self.http,
            self.reconciler.steps,
            self.reconciler.config,
            self.org,
        )
        entered, go = asyncio.Event(), asyncio.Event()
        real = first._schedule  # pyright: ignore[reportPrivateUsage]

        async def held(row: store.Row) -> str | None:
            entered.set()
            await go.wait()
            return await real(row)

        first._schedule = held  # type: ignore[method-assign]
        stale = asyncio.create_task(first.reconcile())
        await entered.wait()
        delete = asyncio.create_task(
            self.definitions.delete(self.org, self.slug)
        )
        second = asyncio.create_task(self.reconciler.reconcile())
        await asyncio.wait([second], timeout=1)
        self.assertFalse(second.done())
        go.set()
        await asyncio.gather(stale, delete, second)
        # The pass that the delete notifies.
        await self.reconciler.reconcile()
        self.assertNotIn(slug, self.scheduler.tasks)
        self.assertEqual(await self._bindings(), [])

    async def test_pass_resumed_after_a_removal_writes_nothing(self) -> None:
        # WFL-5: the first pass read the binding, then stops before it
        # locks the row. The removal and another pass finish first.
        await self._activate(self.trigger)
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        slug = f'workflow-{binding["id"]}'
        entered, go = asyncio.Event(), asyncio.Event()
        pool, opened = self.pool, 0

        @contextlib.asynccontextmanager
        async def connection() -> typing.AsyncIterator[typing.Any]:
            nonlocal opened
            opened += 1
            if opened == 2:  # The first lock, after the read.
                entered.set()
                await go.wait()
            async with pool.connection() as conn:
                yield conn

        first = bindings.Reconciler(
            types.SimpleNamespace(connection=connection),  # type: ignore[arg-type]
            self.http,
            self.reconciler.steps,
            self.reconciler.config,
            self.org,
        )
        stale = asyncio.create_task(first.reconcile())
        await entered.wait()
        await self.definitions.delete(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertNotIn(slug, self.scheduler.tasks)
        self.assertEqual(await self._bindings(), [])
        calls = list(self.scheduler.calls)
        go.set()
        await stale
        self.assertEqual(self.scheduler.calls, calls)
        self.assertNotIn(slug, self.scheduler.tasks)


class WebhookTestCase(ReconcilerTestCase):
    def _trigger(self, rule_filter: str | None = None) -> workflows.Trigger:
        return workflows.Trigger(
            'hook',
            'webhook',
            {'webhook_id': self.webhook, 'filter': rule_filter},
        )

    async def test_rule_carries_the_delivery_id_selector(self) -> None:
        trigger = workflows.Trigger(
            'hook',
            'webhook',
            {
                'webhook_id': self.webhook,
                'delivery_id_selector': '/payload/alerts/0/fingerprint',
            },
        )
        await self._activate(trigger)
        await self.reconciler.reconcile()
        [rule] = await self._rules()
        self.assertEqual(
            json.loads(rule['config'])['delivery_id_selector'],
            '/payload/alerts/0/fingerprint',
        )

    async def test_rule_follows_the_binding(self) -> None:
        await self._activate(self._trigger())
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertEqual(binding['target_id'], self.webhook)
        config = {
            'workflow_slug': self.slug,
            'trigger': 'hook',
            'binding': str(binding['id']),
        }
        [rule] = await self._rules()
        self.assertEqual(rule['handler'], bindings.HANDLER)
        self.assertEqual(rule['filter'], 'true')
        self.assertEqual(json.loads(rule['config']), config)

        await self.reconciler.reconcile()
        self.assertEqual(len(await self._rules()), 1)

        # A new active version with a filter replaces the rule.
        await self._activate(self._trigger('payload.action == "opened"'))
        await self.reconciler.reconcile()
        [rule] = await self._rules()
        self.assertEqual(rule['filter'], 'payload.action == "opened"')

        # A pause keeps the rule: the run endpoint refuses with 409.
        await self.definitions.pause(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertEqual(len(await self._rules()), 1)

        await self.definitions.delete(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertEqual(await self._rules(), [])
        self.assertEqual(await self._bindings(), [])

    async def test_rule_matches_only_its_own_binding_field(self) -> None:
        """A node id that equals another binding's id matches nothing."""
        await self._activate(self._trigger())
        [first] = await self._bindings()
        await self._activate(
            self._trigger(),
            workflows.Trigger(
                str(first['id']), 'webhook', {'webhook_id': self.webhook}
            ),
        )
        await self.reconciler.reconcile()
        before = await self._rule_ids()
        self.assertEqual(len(before), 2)
        # A second pass finds both rules as they are: it writes nothing.
        await self.reconciler.reconcile()
        self.assertEqual(await self._rule_ids(), before)

    async def _rule_ids(self) -> list[int]:
        records = await self.graph.execute(
            """
            MATCH (r:WebhookRule)-[:ACTIONS]->(:Webhook {{id: {webhook}}})
            RETURN id(r) AS id
            """,
            {'webhook': self.webhook},
            ['id'],
        )
        return sorted(int(graph.parse_agtype(r['id'])) for r in records)

    async def test_failed_replacement_keeps_the_rule(self) -> None:
        """The delete and the create of a rule commit together."""
        await self._activate(self._trigger())
        await self.reconciler.reconcile()
        before = await self._rule_ids()
        self.assertEqual(len(before), 1)
        await self._activate(
            workflows.Trigger('hook', 'webhook', {'webhook_id': 'elsewhere'})
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'failed')
        self.assertEqual(await self._rule_ids(), before)

    async def test_webhook_outside_the_org_fails(self) -> None:
        await self._activate(
            workflows.Trigger('hook', 'webhook', {'webhook_id': 'elsewhere'})
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'failed')
        self.assertIn(
            "'elsewhere' is not in the organization", binding['error']
        )
        self.assertEqual(await self._rules(), [])

    def _spy(self) -> mock.MagicMock:
        """Record the Cypher of every graph statement from here on."""
        spy = mock.patch.object(
            self.graph,
            '_execute_on',
            wraps=self.graph._execute_on,  # pyright: ignore[reportPrivateUsage]
        ).start()
        self.addCleanup(mock.patch.stopall)
        return spy

    @staticmethod
    def _deleted(spy: mock.MagicMock) -> bool:
        return any('DETACH DELETE' in c.args[1] for c in spy.call_args_list)

    async def _node(self, label: str, node_id: str) -> None:
        """Make a node that the test removes after."""
        await self.graph.execute(
            'CREATE (n:' + label + ' {{id: {id}, slug: {id}, name: {id}}})'
            ' RETURN n.id AS id',
            {'id': node_id},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            """
            MATCH (n {{id: {id}}})
            OPTIONAL MATCH (r:WebhookRule)-[:ACTIONS]->(n)
            DETACH DELETE r, n
            RETURN 1 AS ok
            """,
            {'id': node_id},
            ['ok'],
        )

    async def test_filter_change_updates_the_rule_in_place(self) -> None:
        """A changed filter is a SET on the rule: no delete to fail."""
        await self._activate(self._trigger())
        await self.reconciler.reconcile()
        before = await self._rule_ids()
        self.assertEqual(len(before), 1)
        await self._activate(self._trigger('payload.action == "opened"'))
        spy = self._spy()
        self.assertFalse(await self.reconciler.reconcile())
        self.assertFalse(self._deleted(spy))
        self.assertEqual(await self._rule_ids(), before)
        [rule] = await self._rules()
        self.assertEqual(rule['filter'], 'payload.action == "opened"')
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertEqual(binding['target_id'], self.webhook)

    async def test_webhook_change_replaces_the_rule(self) -> None:
        await self._activate(self._trigger())
        await self.reconciler.reconcile()
        other = f'{self.webhook}-2'
        await self._node('Webhook', other)
        await self.graph.execute(
            """
            MATCH (w:Webhook {{id: {webhook}}}), (o:Organization {{id: {org}}})
            CREATE (w)-[:BELONGS_TO]->(o)
            RETURN w.id AS id
            """,
            {'webhook': other, 'org': self.org},
            ['id'],
        )
        await self._activate(
            workflows.Trigger('hook', 'webhook', {'webhook_id': other})
        )
        spy = self._spy()
        await self.reconciler.reconcile()
        self.assertTrue(self._deleted(spy))
        self.assertEqual(await self._rules(), [])
        records = await self.graph.execute(
            """
            MATCH (r:WebhookRule)-[:ACTIONS]->(:Webhook {{id: {webhook}}})
            RETURN r.handler_config AS config
            """,
            {'webhook': other},
            ['config'],
        )
        self.assertEqual(len(records), 1)
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertEqual(binding['target_id'], other)

    async def test_in_place_update_keeps_the_org_check(self) -> None:
        """A rule whose webhook left the org is not updated."""
        await self._activate(self._trigger())
        await self.reconciler.reconcile()
        before = await self._rule_ids()
        other = f'{self.org}-2'
        await self._node('Organization', other)
        await self.graph.execute(
            """
            MATCH (w:Webhook {{id: {webhook}}})-[e:BELONGS_TO]->()
            DELETE e
            WITH w
            MATCH (o:Organization {{id: {org}}})
            CREATE (w)-[:BELONGS_TO]->(o)
            RETURN w.id AS id
            """,
            {'webhook': self.webhook, 'org': other},
            ['id'],
        )
        await self._activate(self._trigger('payload.action == "opened"'))
        self.assertTrue(await self.reconciler.reconcile())
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'failed')
        self.assertIn('is not in the organization', binding['error'])
        self.assertEqual(await self._rule_ids(), before)
        [rule] = await self._rules()
        self.assertEqual(rule['filter'], 'true')


class RetryTestCase(ReconcilerTestCase):
    trigger = workflows.Trigger('tick', 'schedule', {'cron': '0 9 * * *'})

    def test_backoff_resets_after_a_clean_pass(self) -> None:
        self.reconciler.retry_delays = (5.0, 15.0, 30.0, 60.0)
        self.reconciler.config.reconcile_interval = 45.0
        waits = [
            self.reconciler._next_wait(failed)  # pyright: ignore[reportPrivateUsage]
            for failed in (True, True, True, True, True, False, True)
        ]
        self.assertEqual(waits, [5.0, 15.0, 30.0, 45.0, 45.0, 45.0, 5.0])

    def test_permanent_failure_waits_the_interval(self) -> None:
        """A binding that never syncs does not keep the passes early."""
        self.reconciler.retry_delays = (5.0, 15.0)
        self.reconciler.config.reconcile_interval = 300.0
        waits = [
            self.reconciler._next_wait(True)  # pyright: ignore[reportPrivateUsage]
            for _ in range(5)
        ]
        self.assertEqual(waits, [5.0, 15.0, 300.0, 300.0, 300.0])

    async def test_failed_binding_is_retried_before_the_interval(
        self,
    ) -> None:
        self.reconciler.retry_delays = (0.01, 0.02, 0.05)
        self.reconciler.config.reconcile_interval = 3600.0
        await self._activate(self.trigger)
        self.scheduler.fail = 500
        #: Whether each pass left a binding failed, as it ends.
        passes: asyncio.Queue[bool] = asyncio.Queue()
        reconcile = self.reconciler.reconcile

        async def counted() -> bool:
            failed = await reconcile()
            passes.put_nowait(failed)
            return failed

        mock.patch.object(self.reconciler, 'reconcile', counted).start()
        self.addCleanup(mock.patch.stopall)
        stop = asyncio.Event()
        loop = asyncio.create_task(self.reconciler.run_forever(stop))
        try:
            # Three passes fail, each after a retry delay, not the
            # hour of the interval.
            async with asyncio.timeout(10):
                for _ in range(3):
                    self.assertTrue(await passes.get())
                self.scheduler.fail = None
                self.assertFalse(await passes.get())
            [binding] = await self._bindings()
            self.assertEqual(binding['sync_state'], 'synced')
            # A clean pass waits the interval again.
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(passes.get(), 0.3)
            self.assertEqual(
                self.reconciler._failed_passes,  # pyright: ignore[reportPrivateUsage]
                0,
            )
        finally:
            stop.set()
            await loop


class TicketStateChangedTestCase(ReconcilerTestCase):
    async def test_binding_syncs_without_a_call(self) -> None:
        await self._activate(
            workflows.Trigger('done', 'ticket_state_changed', {'outcomes': []})
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertIsNone(binding['target_id'])
        self.assertEqual(self.scheduler.calls, [])
        self.assertEqual(await self._rules(), [])

        await self.definitions.delete(self.org, self.slug)
        await self.reconciler.reconcile()
        self.assertEqual(await self._bindings(), [])

    async def test_labels_changed_binding_syncs_without_a_call(self) -> None:
        await self._activate(
            workflows.Trigger(
                'labelled', 'ticket_labels_changed', {'added': ['flow']}
            )
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertIsNone(binding['target_id'])
        self.assertEqual(self.scheduler.calls, [])
        self.assertEqual(await self._rules(), [])

    async def test_slack_message_binding_syncs_without_a_call(self) -> None:
        await self._activate(
            workflows.Trigger('said', 'slack_message', {'pattern': 'help'})
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertIsNone(binding['target_id'])
        self.assertEqual(self.scheduler.calls, [])
        self.assertEqual(await self._rules(), [])

    async def test_fields_changed_binding_syncs_without_a_call(self) -> None:
        await self._activate(
            workflows.Trigger(
                'moved', 'ticket_fields_changed', {'fields': ['stage']}
            )
        )
        await self.reconciler.reconcile()
        [binding] = await self._bindings()
        self.assertEqual(binding['sync_state'], 'synced')
        self.assertIsNone(binding['target_id'])
        self.assertEqual(self.scheduler.calls, [])
        self.assertEqual(await self._rules(), [])
