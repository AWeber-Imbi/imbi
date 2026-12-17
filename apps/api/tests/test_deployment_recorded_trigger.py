"""Tests for the ``deployment_recorded`` workflow trigger.

These run against the live Postgres and graph that ``root:services``
boots.
"""

import datetime
import typing
import unittest
import uuid
from unittest import mock

import pydantic
from psycopg.types import json as pg_json

from apps.api.tests.endpoints.test_workflow_runs import HeldRunStore
from imbi.api import tickets, workflows
from imbi.api.workflows import deployment_trigger, shipped, sweeper
from imbi.common import clickhouse, deployments, graph
from imbi.common.workflows.registry import deployment_recorded

# ``activated_at`` comes from the Postgres clock. Fixed times far from
# now keep their order when the test clock is not the same.
AFTER_ACTIVATION = datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)
BEFORE_ACTIVATION = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)

PAYLOAD = {
    'project': 'p1',
    'project_slug': 'web',
    'environment': 'production',
    'status': 'success',
    'version': '1.2.0',
    'sha': 'abc1234',
    'previous_sha': 'def5678',
    'performed_by': None,
    'is_rollback': False,
    'pull_requests': [],
    'ticket_keys': [],
}


class TicketKeysTestCase(unittest.TestCase):
    def test_keys_in_title_and_branch(self) -> None:
        self.assertEqual(
            shipped.ticket_keys(
                'Fix the build (T-12)', 'feature/t-3-and-T-12'
            ),
            ['T-3', 'T-12'],
        )

    def test_no_key_inside_a_word_or_number(self) -> None:
        self.assertEqual(
            shipped.ticket_keys('ABT-12 PT-9', 'T-12x T-'), ['ABT-12', 'PT-9']
        )

    def test_leading_zeros_are_one_key(self) -> None:
        self.assertEqual(shipped.ticket_keys('T-007', 't-7'), ['T-7'])


class PreviousAndRollbackTestCase(unittest.TestCase):
    def test_first_deployment(self) -> None:
        self.assertEqual(
            deployment_trigger.previous_and_rollback('abc1234', []),
            (None, False),
        )

    def test_forward(self) -> None:
        self.assertEqual(
            deployment_trigger.previous_and_rollback(
                'ccc3333', ['bbb2222', 'aaa1111']
            ),
            ('bbb2222', False),
        )

    def test_older_commit_is_a_rollback(self) -> None:
        self.assertEqual(
            deployment_trigger.previous_and_rollback(
                'aaa1111', ['bbb2222', 'aaa1111abcdef']
            ),
            ('bbb2222', True),
        )

    def test_redeploy_of_previous_is_not_a_rollback(self) -> None:
        self.assertEqual(
            deployment_trigger.previous_and_rollback(
                'bbb2222', ['bbb2222', 'bbb2222']
            ),
            ('bbb2222', False),
        )


class ParamsTestCase(unittest.TestCase):
    def test_unknown_status_is_refused(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            deployment_recorded.Params.model_validate({'statuses': ['failed']})

    def test_sample_output_is_valid(self) -> None:
        deployment_recorded.Output.model_validate(
            deployment_recorded.STEP.sample_output
        )


class _WorkflowTestCase(unittest.IsolatedAsyncioTestCase):
    """An org with a workflow, in the live Postgres."""

    async def asyncSetUp(self) -> None:
        self.suffix = uuid.uuid4().hex[:10]
        self.org = f'dpt-{self.suffix}'
        self.slug = f'wf-{self.suffix}'
        await workflows.initialize()
        await tickets.initialize()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.addAsyncCleanup(self._cleanup)
        self.definitions = workflows.WorkflowStore(self.pool)
        await self.definitions.create(
            self.org,
            self.slug,
            workflows.Definition(
                name='Ship notes',
                description='',
                owner_team_id='team',
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author='ops@example.com',
            ),
        )
        self.outbox = deployment_trigger.Outbox(self.pool)

    async def _cleanup(self) -> None:
        async with self.pool.connection() as conn:
            for table in (
                'workflow_runtime.runs',
                'workflows.trigger_bindings',
                'workflows.workflows',
                'workflows.deployment_outbox',
                'tickets.tickets',
            ):
                await conn.execute(
                    f'DELETE FROM {table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.pool.close()

    async def _activate(self, **params: typing.Any) -> None:
        await self.definitions.activate(
            self.org,
            self.slug,
            1,
            'ops@example.com',
            [workflows.Trigger('deployed', deployment_trigger.KIND, params)],
        )

    async def _runs(self) -> list[dict[str, typing.Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT trigger_node_id, origin_kind, origin_id, origin,'
                ' payload, idempotency_key FROM workflow_runtime.runs'
                ' WHERE organization_id = %s ORDER BY created_at',
                (self.org,),
            )
            names = [c.name for c in cur.description or []]
            return [
                dict(zip(names, r, strict=True)) for r in await cur.fetchall()
            ]

    async def _row(
        self,
        deployment_id: str | None = None,
        *,
        environment: str = 'production',
        status: str = 'success',
        project_id: str = 'p1',
        created_at: datetime.datetime = AFTER_ACTIVATION,
        recorded_at: datetime.datetime | None = None,
    ) -> str:
        """Write an outbox row and return its deployment id."""
        deployment_id = deployment_id or uuid.uuid4().hex
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflows.deployment_outbox (organization_id,'
                ' deployment_id, project_id, environment, status,'
                ' performed_by, recorded_at, created_at)'
                ' VALUES (%s, %s, %s, %s, %s, NULL, %s, %s)',
                (
                    self.org,
                    deployment_id,
                    project_id,
                    environment,
                    status,
                    recorded_at or datetime.datetime.now(datetime.UTC),
                    created_at,
                ),
            )
        return deployment_id

    async def _pending(self, deployment_id: str) -> list[typing.Any]:
        return await self.outbox.pending(deployment_id)


class DeploymentTriggerTestCase(_WorkflowTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.payload = mock.AsyncMock(return_value=PAYLOAD)
        self.trigger = deployment_trigger.DeploymentTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            self.payload,
        )

    async def test_deployment_starts_one_run(self) -> None:
        await self._activate()
        deployment_id = await self._row()
        await self.trigger.start(deployment_id)
        [run] = await self._runs()
        self.assertEqual(run['origin_kind'], 'deployment_recorded')
        self.assertEqual(run['origin_id'], deployment_id)
        self.assertEqual(
            run['origin'],
            {
                'kind': 'deployment_recorded',
                'deployment_id': deployment_id,
                'project_id': 'p1',
                'environment': 'production',
                'status': 'success',
            },
        )
        self.assertEqual(run['payload'], PAYLOAD)
        self.assertEqual(
            run['idempotency_key'], f'deployed:{deployment_id}:success'
        )
        self.assertEqual(await self._pending(deployment_id), [])

    async def test_environment_filter(self) -> None:
        await self._activate(environments=['staging'])
        deployment_id = await self._row(environment='production')
        await self.trigger.start(deployment_id)
        self.assertEqual(await self._runs(), [])
        # The row is done: the binding does not match it.
        self.assertEqual(await self._pending(deployment_id), [])
        await self.trigger.start(await self._row(environment='staging'))
        self.assertEqual(len(await self._runs()), 1)

    async def test_status_filter(self) -> None:
        await self._activate(statuses=['failure'])
        await self.trigger.start(await self._row(status='success'))
        self.assertEqual(await self._runs(), [])
        await self.trigger.start(await self._row(status='failure'))
        [run] = await self._runs()
        self.assertEqual(run['origin']['status'], 'failure')

    async def test_project_filter(self) -> None:
        await self._activate(projects=['p2'])
        await self.trigger.start(await self._row(project_id='p1'))
        self.assertEqual(await self._runs(), [])
        await self.trigger.start(await self._row(project_id='p2'))
        self.assertEqual(len(await self._runs()), 1)

    async def test_deployment_before_activation_starts_nothing(
        self,
    ) -> None:
        await self._activate()
        deployment_id = await self._row(created_at=BEFORE_ACTIVATION)
        await self.trigger.start(deployment_id)
        self.assertEqual(await self._runs(), [])
        self.payload.assert_not_awaited()

    async def test_repeat_starts_no_second_run(self) -> None:
        """The gateway and the promote watcher can both report one
        deployment; a second row of it starts nothing new."""
        await self._activate()
        deployment_id = await self._row()
        await self.trigger.start(deployment_id)
        await self._row(deployment_id)
        await self.trigger.start(deployment_id)
        self.assertEqual(len(await self._runs()), 1)
        self.assertEqual(await self._pending(deployment_id), [])

    async def test_failed_payload_keeps_the_row(self) -> None:
        await self._activate()
        self.payload.side_effect = RuntimeError('The graph is not open')
        deployment_id = await self._row()
        await self.trigger.start(deployment_id)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(len(await self._pending(deployment_id)), 1)

    async def test_expired_row_drops_without_a_run(self) -> None:
        """A retry more than three hours after the deployment starts
        nothing."""
        await self._activate()
        deployment_id = await self._row(
            recorded_at=datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(hours=3, minutes=1)
        )
        await self.trigger.start(deployment_id)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(await self._pending(deployment_id), [])
        self.payload.assert_not_awaited()

    async def test_deleted_deployment_drops_the_row(self) -> None:
        await self._activate()
        self.payload.side_effect = deployment_trigger.DeploymentGone('d1')
        deployment_id = await self._row()
        await self.trigger.start(deployment_id)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(await self._pending(deployment_id), [])

    async def test_sweep_starts_missed_runs(self) -> None:
        trigger = mock.AsyncMock()
        with mock.patch.object(
            sweeper, '_try_sweep_lock', mock.AsyncMock(return_value=True)
        ):
            await sweeper.sweep_once(
                mock.AsyncMock(unarchived=mock.AsyncMock(return_value=[])),
                deployments=trigger,
            )
        trigger.start.assert_awaited_once_with()


class FakeExecute:
    """Answers the trigger's org lookup."""

    def __init__(self, organization_id: str | None) -> None:
        self.organization_id = organization_id

    async def __call__(
        self,
        _query: str,
        _params: dict[str, typing.Any] | None = None,
        _columns: list[str] | None = None,
        _raw: bool = False,
    ) -> list[dict[str, typing.Any]]:
        if self.organization_id is None:
            return []
        return [{'id': f'"{self.organization_id}"'}]


class WriteTestCase(_WorkflowTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.trigger = deployment_trigger.DeploymentTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            mock.AsyncMock(return_value=PAYLOAD),
        )

    def _event(self, **changes: typing.Any) -> deployments.Recorded:
        values: dict[str, typing.Any] = {
            'deployment_id': uuid.uuid4().hex,
            'org_slug': 'eng',
            'project_id': 'p1',
            'env_slug': 'production',
            'status': 'success',
            'timestamp': datetime.datetime.now(datetime.UTC),
            'performed_by': 'person@example.com',
            **changes,
        }
        return deployments.Recorded(**values)

    async def _write(
        self, event: deployments.Recorded, org: str | None = None
    ) -> bool:
        async with self.pool.connection() as conn, conn.transaction():
            return await self.trigger.write(
                FakeExecute(org or self.org), conn, event
            )

    async def test_finished_deployment_writes_a_row(self) -> None:
        await self._activate()
        event = self._event(status='rolled_back')
        self.assertTrue(await self._write(event))
        [row] = await self._pending(event.deployment_id)
        self.assertEqual(
            {
                k: row[k]
                for k in (
                    'organization_id',
                    'project_id',
                    'environment',
                    'status',
                    'performed_by',
                )
            },
            {
                'organization_id': self.org,
                'project_id': 'p1',
                'environment': 'production',
                'status': 'failure',
                'performed_by': 'person@example.com',
            },
        )

    async def test_unfinished_deployment_writes_nothing(self) -> None:
        await self._activate()
        for status in ('pending', 'in_progress'):
            event = self._event(status=status)
            self.assertFalse(await self._write(event))
            self.assertEqual(await self._pending(event.deployment_id), [])

    async def test_old_deployment_writes_nothing(self) -> None:
        await self._activate()
        event = self._event(
            timestamp=datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(hours=3, minutes=1)
        )
        self.assertFalse(await self._write(event))
        self.assertEqual(await self._pending(event.deployment_id), [])

    async def test_org_without_binding_writes_nothing(self) -> None:
        event = self._event()
        self.assertFalse(await self._write(event))
        self.assertEqual(await self._pending(event.deployment_id), [])

    async def test_unknown_org_writes_nothing(self) -> None:
        await self._activate()
        event = self._event()
        async with self.pool.connection() as conn, conn.transaction():
            self.assertFalse(
                await self.trigger.write(FakeExecute(None), conn, event)
            )


class FakeGraph:
    """Answers the payload's two graph queries."""

    def __init__(
        self,
        deployment: dict[str, typing.Any],
        earlier: list[dict[str, typing.Any]],
    ) -> None:
        self.deployment = deployment
        self.earlier = earlier
        self.params: list[dict[str, typing.Any]] = []

    async def execute(
        self,
        query: str,
        params: dict[str, typing.Any],
        _columns: list[str],
    ) -> list[dict[str, typing.Any]]:
        self.params.append(params)
        if 'p.slug AS project_slug' in query:
            return [self.deployment] if self.deployment else []
        return self.earlier


def _agtype(value: str | None) -> str | None:
    return None if value is None else f'"{value}"'


class FactsTestCase(_WorkflowTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.graph = FakeGraph(
            {
                'project_slug': _agtype('web'),
                'created_at': _agtype('2026-11-30T12:00:00+00:00'),
                'performed_by': _agtype('person@example.com'),
                'tag': _agtype('1.2.0'),
                'committish': _agtype('ccc3333'),
            },
            [
                {
                    'created_at': _agtype('2026-11-29T12:00:00+00:00'),
                    'committish': _agtype('bbb2222'),
                },
                # A later deployment does not count as earlier.
                {
                    'created_at': _agtype('2026-12-01T12:00:00+00:00'),
                    'committish': _agtype('fff9999'),
                },
                {
                    'created_at': _agtype('2026-11-28T12:00:00+00:00'),
                    'committish': _agtype('aaa1111'),
                },
            ],
        )
        self.facts = deployment_trigger.Facts(
            self.pool, lambda: typing.cast(graph.Graph, self.graph)
        )
        self.pr_rows: list[dict[str, typing.Any]] = []
        self.query = mock.AsyncMock(side_effect=self._clickhouse)
        patch = mock.patch.object(clickhouse, 'query', self.query)
        patch.start()
        self.addCleanup(patch.stop)

    async def _clickhouse(
        self, sql: str, params: dict[str, typing.Any]
    ) -> list[dict[str, typing.Any]]:
        if 'FROM pull_requests' not in sql:
            return [
                {
                    'sha': 'bbb2222' + '0' * 33,
                    'at': datetime.datetime(
                        2026, 11, 29, 10, tzinfo=datetime.UTC
                    ),
                },
                {
                    'sha': 'ccc3333' + '0' * 33,
                    'at': datetime.datetime(
                        2026, 11, 30, 10, tzinfo=datetime.UTC
                    ),
                },
            ]
        self.pr_params = params
        return self.pr_rows

    def _row(self, **changes: typing.Any) -> dict[str, typing.Any]:
        return {
            'organization_id': self.org,
            'deployment_id': 'd1',
            'project_id': 'p1',
            'environment': 'production',
            'status': 'success',
            'performed_by': None,
            **changes,
        }

    async def _ticket(
        self,
        short_id: str,
        pr_url: str | None,
        parent: uuid.UUID | None = None,
    ) -> uuid.UUID:
        ticket_id = uuid.uuid4()
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.tickets (id, organization_id, short_id,'
                ' title, description, origin_kind, origin_id, origin, owner,'
                ' assignee_kind, assignee, status, parent_id)'
                " VALUES (%s, %s, %s, 't', 'd', 'human', 'x', %s,"
                " 'owner@example.com', 'person', 'owner@example.com', 'open',"
                ' %s)',
                (
                    ticket_id,
                    self.org,
                    short_id,
                    pg_json.Jsonb({'kind': 'human'}),
                    parent,
                ),
            )
            if pr_url is None:
                return ticket_id
            await conn.execute(
                'INSERT INTO tickets.ticket_links (organization_id,'
                ' ticket_id, url, kind, added_by_kind, added_by)'
                " VALUES (%s, %s, %s, 'pull_request', 'human',"
                " 'owner@example.com')",
                (self.org, ticket_id, pr_url),
            )
        return ticket_id

    async def test_ancestors_of_a_linked_ticket(self) -> None:
        url = 'https://github.com/example/web/pull/44'
        self.pr_rows = [
            {
                'pr_number': 44,
                'title': 'Fix the login',
                'url': url,
                'author': 'octocat',
                'head_ref': 'fix-login',
                'merged_by': 'hubot',
            }
        ]
        root = await self._ticket('T-50', None)
        parent = await self._ticket('T-51', None, root)
        await self._ticket('T-52', url, parent)
        await self._ticket('T-53', None, root)  # a sibling: not shipped
        payload = await self.facts.payload(self._row())
        self.assertEqual(
            payload['pull_requests'][0]['ticket_keys'],
            ['T-50', 'T-51', 'T-52'],
        )
        self.assertEqual(payload['ticket_keys'], ['T-50', 'T-51', 'T-52'])

    async def test_payload(self) -> None:
        url = 'https://github.com/example/web/pull/42'
        self.pr_rows = [
            {
                'pr_number': 42,
                'title': 'Fix the build (t-12)',
                'url': url,
                'author': 'octocat',
                'head_ref': 'feature/T-3-fix',
                'merged_by': 'hubot',
                # The body is not read: the query does not select it.
            },
            {
                'pr_number': 43,
                'title': 'Bump ABC-12',
                'url': 'https://github.com/example/web/pull/43',
                'author': 'dependabot[bot]',
                'head_ref': '',
                'merged_by': '',
            },
        ]
        await self._ticket('T-40', url.upper() + '/')
        for short_id in ('T-3', 'T-12'):
            await self._ticket(short_id, None)
        payload = await self.facts.payload(self._row())
        self.assertEqual(
            payload,
            {
                'project': 'p1',
                'project_slug': 'web',
                'environment': 'production',
                'status': 'success',
                'version': '1.2.0',
                'sha': 'ccc3333',
                'previous_sha': 'bbb2222',
                'performed_by': 'person@example.com',
                'is_rollback': False,
                'pull_requests': [
                    {
                        'url': url,
                        'number': 42,
                        'title': 'Fix the build (t-12)',
                        'branch': 'feature/T-3-fix',
                        'author': 'octocat',
                        'merged_by': 'hubot',
                        'ticket_keys': ['T-3', 'T-12', 'T-40'],
                    },
                    {
                        'url': 'https://github.com/example/web/pull/43',
                        'number': 43,
                        # Not a ticket of the organization.
                        'title': 'Bump ABC-12',
                        'branch': '',
                        'author': 'dependabot[bot]',
                        'merged_by': '',
                        'ticket_keys': [],
                    },
                ],
                'ticket_keys': ['T-3', 'T-12', 'T-40'],
            },
        )
        deployment_recorded.Output.model_validate(payload)
        self.assertEqual(
            (self.pr_params['since'], self.pr_params['until']),
            (
                datetime.datetime(2026, 11, 29, 10, tzinfo=datetime.UTC),
                datetime.datetime(2026, 11, 30, 10, tzinfo=datetime.UTC),
            ),
        )
        self.assertEqual(self.pr_params['limit'], 100)

    async def test_history_stops_at_the_deployment(self) -> None:
        """The query cuts the history at the deployment before its
        limit, so newer deployments cannot crowd out the previous
        one."""
        await self.facts.payload(self._row())
        self.assertEqual(
            self.graph.params[-1]['before'], '2026-11-30T12:00:00+00:00'
        )

    async def test_pull_request_body_is_not_read(self) -> None:
        await self.facts.payload(self._row())
        pr_sql = self.query.await_args_list[-1].args[0]
        self.assertIn('FROM pull_requests', pr_sql)
        self.assertNotIn('body', pr_sql)

    async def test_rollback(self) -> None:
        self.graph.deployment['committish'] = _agtype('aaa1111')
        self.graph.deployment['tag'] = None
        payload = await self.facts.payload(self._row())
        self.assertTrue(payload['is_rollback'])
        self.assertEqual(payload['version'], 'aaa1111')
        self.assertEqual(payload['previous_sha'], 'bbb2222')
        # The rollback commit is older than the previous one: no range.
        self.assertEqual(payload['pull_requests'], [])

    async def test_first_deployment_has_no_pull_requests(self) -> None:
        self.graph.earlier = []
        payload = await self.facts.payload(self._row())
        self.assertIsNone(payload['previous_sha'])
        self.assertEqual(payload['pull_requests'], [])
        self.query.assert_not_awaited()

    async def test_clickhouse_failure_starts_without_pull_requests(
        self,
    ) -> None:
        self.query.side_effect = RuntimeError('down')
        payload = await self.facts.payload(self._row())
        self.assertEqual(payload['pull_requests'], [])

    async def test_missing_deployment_raises(self) -> None:
        self.graph.deployment = {}
        with self.assertRaises(deployment_trigger.DeploymentGone):
            await self.facts.payload(self._row())


class AnnouncedWriteTestCase(_WorkflowTestCase):
    """A deployment write and its outbox row, in the live graph."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The org id is ``self.org``; each test has its own nodes.
        self.org_slug = f'dpt-org-{self.suffix}'
        self.project_id = f'dpt-project-{self.suffix}'
        self.release_id = f'dpt-release-{self.suffix}'
        self.env = f'dpt-env-{self.suffix}'
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        await self._graph_cleanup()
        self.addAsyncCleanup(self._graph_cleanup)
        await self.graph.execute(
            """
            MERGE (o:Organization {{slug: {org}}})
            SET o.id = {org_id}
            MERGE (p:Project {{id: {project_id}}})
            SET p.slug = 'web'
            MERGE (e:Environment {{slug: {env}}})
            MERGE (e)-[:BELONGS_TO]->(o)
            MERGE (r:Release {{id: {release_id}}})
            SET r.tag = '1.0.0', r.committish = 'abc1234'
            MERGE (p)-[:HAS_RELEASE]->(r)
            RETURN p.id AS id
            """,
            {
                'org': self.org_slug,
                'org_id': self.org,
                'project_id': self.project_id,
                'env': self.env,
                'release_id': self.release_id,
            },
            ['id'],
        )
        self.recorded = mock.AsyncMock()
        trigger = deployment_trigger.DeploymentTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            mock.AsyncMock(return_value=PAYLOAD),
        )
        self.announcer = mock.Mock(wraps=trigger)
        self.announcer.write = mock.AsyncMock(side_effect=trigger.write)
        # No runs here: the trigger tests start them.
        self.announcer.recorded = self.recorded
        patch = mock.patch.object(deployments, '_announcer', self.announcer)
        patch.start()
        self.addCleanup(patch.stop)

    async def _graph_cleanup(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project_id}}})
            OPTIONAL MATCH (p)<-[:BELONGS_TO]-(d:Deployment)
            DETACH DELETE d
            RETURN 1 AS ok
            """,
            {'project_id': self.project_id},
            ['ok'],
        )
        for label, key, value in (
            ('Project', 'id', self.project_id),
            ('Release', 'id', self.release_id),
            ('Environment', 'slug', self.env),
            ('Organization', 'slug', self.org_slug),
        ):
            await self.graph.execute(
                f'MATCH (n:{label} {{{{{key}: {{value}}}}}}) '
                'DETACH DELETE n RETURN 1 AS ok',
                {'value': value},
                ['ok'],
            )

    async def _upsert(
        self, **changes: typing.Any
    ) -> deployments.UpsertResult | None:
        values: dict[str, typing.Any] = {
            'org_slug': self.org_slug,
            'project_id': self.project_id,
            'env_slug': self.env,
            'release_id': self.release_id,
            'status': 'success',
            'external_run_id': uuid.uuid4().hex,
            'announce': True,
            **changes,
        }
        return await deployments.upsert_deployment(self.graph, **values)

    async def test_binding_writes_the_row_with_the_deployment(self) -> None:
        await self._activate()
        result = await self._upsert()
        assert result is not None
        [row] = await self._pending(result.id)
        self.assertEqual(
            (row['organization_id'], row['project_id'], row['environment']),
            (self.org, self.project_id, self.env),
        )
        [call] = self.recorded.await_args_list
        self.assertEqual(call.args[0].deployment_id, result.id)

    async def test_no_binding_writes_no_row(self) -> None:
        result = await self._upsert()
        assert result is not None
        self.assertEqual(await self._pending(result.id), [])
        self.recorded.assert_not_awaited()

    async def test_failed_outbox_write_rolls_back_the_deployment(
        self,
    ) -> None:
        """The row and the deployment are one transaction."""
        await self._activate()
        self.announcer.write.side_effect = RuntimeError('outbox')
        run_id = uuid.uuid4().hex
        with self.assertRaises(RuntimeError):
            await self._upsert(external_run_id=run_id)
        found = await self.graph.execute(
            'MATCH (d:Deployment {{external_run_id: {run_id}}})'
            ' RETURN d.id AS id',
            {'run_id': run_id},
            ['id'],
        )
        self.assertEqual(found, [])

    async def test_only_a_status_change_writes_a_row(self) -> None:
        await self._activate()
        run_id = uuid.uuid4().hex
        result = await self._upsert(
            external_run_id=run_id, status='in_progress'
        )
        assert result is not None
        self.assertEqual(await self._pending(result.id), [])
        await self._upsert(external_run_id=run_id)
        await self._upsert(external_run_id=run_id)  # a replay
        self.assertEqual(len(await self._pending(result.id)), 1)

    async def test_backfill_writes_no_row(self) -> None:
        await self._activate()
        result = await self._upsert(announce=False)
        assert result is not None
        self.assertEqual(await self._pending(result.id), [])
        self.announcer.write.assert_not_awaited()
