"""Tests for the ``release_recorded`` workflow trigger.

These run against the live Postgres and graph that ``root:services``
boots.
"""

import datetime
import typing
import unittest
import uuid
from unittest import mock

from psycopg.types import json as pg_json

from apps.api.tests.endpoints.test_workflow_runs import HeldRunStore
from imbi.api import tickets, workflows
from imbi.api.endpoints import project_deployments
from imbi.api.workflows import release_trigger, store, sweeper
from imbi.common import clickhouse, graph, models
from imbi.common.workflows.registry import release_recorded

# ``activated_at`` comes from the Postgres clock. Fixed times far from
# now keep their order when the test clock is not the same.
AFTER_ACTIVATION = datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)
BEFORE_ACTIVATION = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)

PAYLOAD = {
    'project': 'p1',
    'project_slug': 'client-lib',
    'version': '1.2.0',
    'sha': 'ccc3333',
    'previous_version': '1.1.0',
    'previous_sha': 'bbb2222',
    'performed_by': None,
    'release_url': None,
    'pull_requests': [],
    'ticket_keys': [],
}


def _at(day: int) -> datetime.datetime:
    return datetime.datetime(2026, 11, day, 10, tzinfo=datetime.UTC)


class ParamsTestCase(unittest.TestCase):
    def test_sample_output_is_valid(self) -> None:
        release_recorded.Output.model_validate(
            release_recorded.STEP.sample_output
        )

    def test_reading_releases_is_required(self) -> None:
        self.assertEqual(
            release_recorded.STEP.required_permissions({}),
            {'project:deployment:read'},
        )


class PreviousReleaseTestCase(unittest.TestCase):
    TAGS: typing.ClassVar[list[dict[str, typing.Any]]] = [
        {'name': '1.0.0', 'sha': 'aaa1111' + '0' * 33},
        {'name': '1.1.0', 'sha': 'bbb2222' + '0' * 33},
        {'name': '1.2.0', 'sha': 'ccc3333' + '0' * 33},
    ]
    AUTHORED: typing.ClassVar[dict[str, datetime.datetime]] = {
        'aaa1111' + '0' * 33: _at(1),
        'bbb2222' + '0' * 33: _at(2),
        'ccc3333' + '0' * 33: _at(3),
    }

    def _name(
        self,
        tag: str,
        sha: str | None,
        tags: list[dict[str, typing.Any]] | None = None,
    ) -> str | None:
        found = release_trigger.previous_release(
            tag, sha, self.TAGS if tags is None else tags, self.AUTHORED
        )
        return None if found is None else str(found['name'])

    def test_the_release_before(self) -> None:
        self.assertEqual(self._name('1.2.0', 'ccc3333'), '1.1.0')

    def test_first_release(self) -> None:
        self.assertIsNone(self._name('1.0.0', 'aaa1111', self.TAGS[:1]))

    def test_a_tag_on_a_newer_commit_is_not_previous(self) -> None:
        """A tag on a newer commit, such as a release branch, is not the
        release before this one."""
        self.assertEqual(self._name('1.1.0', 'bbb2222'), '1.0.0')

    def test_another_tag_on_the_same_commit_is_not_previous(self) -> None:
        tags = [*self.TAGS, {'name': 'v1.2.0', 'sha': 'ccc3333' + '0' * 33}]
        self.assertEqual(self._name('1.2.0', 'ccc3333', tags), '1.1.0')

    def test_unsynced_commit_ranks_every_other_tag(self) -> None:
        """Imbi has not synced the commit of a new tag yet."""
        tags = [*self.TAGS, {'name': '1.3.0', 'sha': 'ddd4444' + '0' * 33}]
        self.assertEqual(self._name('1.3.0', 'ddd4444', tags), '1.2.0')


class _OrgOutbox(release_trigger.Outbox):
    """The outbox rows of one org."""

    def __init__(self, pool: store.Pool, organization_id: str) -> None:
        super().__init__(pool)
        self._organization_id = organization_id

    async def pending(
        self, project_id: str | None = None, tag: str | None = None
    ) -> list[store.Row]:
        return [
            row
            for row in await super().pending(project_id, tag)
            if row['organization_id'] == self._organization_id
        ]


class _WorkflowTestCase(unittest.IsolatedAsyncioTestCase):
    """An org with a workflow, in the live Postgres."""

    async def asyncSetUp(self) -> None:
        self.suffix = uuid.uuid4().hex[:10]
        self.org = f'rrt-{self.suffix}'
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
                name='Close released tickets',
                description='',
                owner_team_id='team',
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author='ops@example.com',
            ),
        )
        self.outbox = release_trigger.Outbox(self.pool)
        # Each test has its own project, so the outbox rows of other
        # tests (the key is the project and the tag) do not collide.
        self.project = f'rrt-project-{self.suffix}'

    async def _cleanup(self) -> None:
        async with self.pool.connection() as conn:
            for table in (
                'workflow_runtime.runs',
                'workflows.trigger_bindings',
                'workflows.workflows',
                'workflows.release_outbox',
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
            [workflows.Trigger('released', release_trigger.KIND, params)],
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
        tag: str = '1.2.0',
        *,
        project_id: str | None = None,
        created_at: datetime.datetime = AFTER_ACTIVATION,
        recorded_at: datetime.datetime | None = None,
    ) -> str:
        """Write an outbox row and return its tag."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflows.release_outbox (organization_id,'
                ' project_id, project_slug, tag, committish, release_url,'
                ' performed_by, recorded_at, created_at)'
                " VALUES (%s, %s, 'client-lib', %s, 'ccc3333', NULL, NULL,"
                ' %s, %s)',
                (
                    self.org,
                    project_id or self.project,
                    tag,
                    recorded_at or datetime.datetime.now(datetime.UTC),
                    created_at,
                ),
            )
        return tag

    async def _pending(
        self, tag: str = '1.2.0', project_id: str | None = None
    ) -> list[typing.Any]:
        return await self.outbox.pending(project_id or self.project, tag)


class ReleaseTriggerTestCase(_WorkflowTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.payload = mock.AsyncMock(return_value=PAYLOAD)
        self.trigger = release_trigger.ReleaseTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            self.payload,
        )

    async def test_release_starts_one_run(self) -> None:
        await self._activate()
        tag = await self._row()
        await self.trigger.start(self.project, tag)
        [run] = await self._runs()
        origin_id = f'{self.project}:1.2.0'
        self.assertEqual(run['origin_kind'], 'release_recorded')
        self.assertEqual(run['origin_id'], origin_id)
        self.assertEqual(
            run['origin'],
            {
                'kind': 'release_recorded',
                'project_id': self.project,
                'tag': '1.2.0',
            },
        )
        self.assertEqual(run['payload'], PAYLOAD)
        self.assertEqual(run['idempotency_key'], f'released:{origin_id}')
        self.assertEqual(await self._pending(tag), [])

    async def test_project_filter(self) -> None:
        other = f'{self.project}-other'
        await self._activate(projects=[other])
        await self.trigger.start(self.project, await self._row())
        self.assertEqual(await self._runs(), [])
        await self.trigger.start(other, await self._row(project_id=other))
        self.assertEqual(len(await self._runs()), 1)

    async def test_release_before_activation_starts_nothing(self) -> None:
        await self._activate()
        tag = await self._row(created_at=BEFORE_ACTIVATION)
        await self.trigger.start(self.project, tag)
        self.assertEqual(await self._runs(), [])
        self.payload.assert_not_awaited()

    async def test_repeat_starts_no_second_run(self) -> None:
        """A release that is announced again (a retry of the cut, or the
        cut and the build) starts nothing new."""
        await self._activate()
        tag = await self._row()
        await self.trigger.start(self.project, tag)
        await self._row(tag)
        await self.trigger.start(self.project, tag)
        self.assertEqual(len(await self._runs()), 1)
        self.assertEqual(await self._pending(tag), [])

    async def test_each_release_starts_a_run(self) -> None:
        await self._activate()
        await self.trigger.start(self.project, await self._row('1.2.0'))
        await self.trigger.start(self.project, await self._row('1.3.0'))
        self.assertEqual(
            [run['origin']['tag'] for run in await self._runs()],
            ['1.2.0', '1.3.0'],
        )

    async def test_failed_payload_keeps_the_row(self) -> None:
        await self._activate()
        self.payload.side_effect = RuntimeError('down')
        tag = await self._row()
        await self.trigger.start(self.project, tag)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(len(await self._pending(tag)), 1)

    async def test_expired_row_drops_without_a_run(self) -> None:
        """A retry more than three hours after the release starts
        nothing."""
        await self._activate()
        tag = await self._row(
            recorded_at=datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(hours=3, minutes=1)
        )
        await self.trigger.start(self.project, tag)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(await self._pending(tag), [])
        self.payload.assert_not_awaited()

    async def test_sweep_starts_missed_runs(self) -> None:
        await self._activate()
        self.payload.side_effect = RuntimeError('down')
        tag = await self._row()
        await self.trigger.start(self.project, tag)
        self.assertEqual(len(await self._pending(tag)), 1)
        self.payload.side_effect = None
        # The sweep reads every pending row; this one reads only the
        # rows of this test's org, so it leaves other tests' rows alone.
        trigger = release_trigger.ReleaseTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            _OrgOutbox(self.pool, self.org),
            self.payload,
        )
        with mock.patch.object(
            sweeper, '_try_sweep_lock', mock.AsyncMock(return_value=True)
        ):
            await sweeper.sweep_once(
                mock.AsyncMock(unarchived=mock.AsyncMock(return_value=[])),
                releases=trigger,
            )
        self.assertEqual(len(await self._runs()), 1)
        self.assertEqual(await self._pending(tag), [])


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
        self.trigger = release_trigger.ReleaseTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            mock.AsyncMock(return_value=PAYLOAD),
        )

    def _event(self, **changes: typing.Any) -> release_trigger.Recorded:
        values: dict[str, typing.Any] = {
            'org_slug': 'eng',
            'project_id': self.project,
            'project_slug': 'client-lib',
            'tag': '1.2.0',
            'committish': 'ccc3333',
            'release_url': 'https://github.com/example/client-lib/releases/1',
            'performed_by': 'person@example.com',
            'timestamp': datetime.datetime.now(datetime.UTC),
            **changes,
        }
        return release_trigger.Recorded(**values)

    async def _write(
        self, event: release_trigger.Recorded, org: str | None = None
    ) -> bool:
        async with self.pool.connection() as conn, conn.transaction():
            return await self.trigger.write(
                FakeExecute(org or self.org), conn, event
            )

    async def test_release_writes_a_row(self) -> None:
        await self._activate()
        self.assertTrue(await self._write(self._event()))
        [row] = await self._pending()
        self.assertEqual(
            {
                k: row[k]
                for k in (
                    'organization_id',
                    'project_id',
                    'project_slug',
                    'tag',
                    'committish',
                    'release_url',
                    'performed_by',
                )
            },
            {
                'organization_id': self.org,
                'project_id': self.project,
                'project_slug': 'client-lib',
                'tag': '1.2.0',
                'committish': 'ccc3333',
                'release_url': (
                    'https://github.com/example/client-lib/releases/1'
                ),
                'performed_by': 'person@example.com',
            },
        )

    async def test_second_write_keeps_one_row(self) -> None:
        await self._activate()
        self.assertTrue(await self._write(self._event()))
        self.assertTrue(await self._write(self._event()))
        self.assertEqual(len(await self._pending()), 1)

    async def test_old_release_writes_nothing(self) -> None:
        await self._activate()
        event = self._event(
            timestamp=datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(hours=3, minutes=1)
        )
        self.assertFalse(await self._write(event))
        self.assertEqual(await self._pending(), [])

    async def test_org_without_binding_writes_nothing(self) -> None:
        self.assertFalse(await self._write(self._event()))
        self.assertEqual(await self._pending(), [])

    async def test_unknown_org_writes_nothing(self) -> None:
        await self._activate()
        async with self.pool.connection() as conn, conn.transaction():
            self.assertFalse(
                await self.trigger.write(
                    FakeExecute(None), conn, self._event()
                )
            )


class FactsTestCase(_WorkflowTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.facts = release_trigger.Facts(self.pool)
        self.tags: list[dict[str, typing.Any]] = [
            {'name': '1.1.0', 'sha': 'bbb2222' + '0' * 33},
            {'name': '1.2.0', 'sha': 'ccc3333' + '0' * 33},
        ]
        self.pr_rows: list[dict[str, typing.Any]] = []
        self.pr_params: dict[str, typing.Any] = {}
        self.query = mock.AsyncMock(side_effect=self._clickhouse)
        patch = mock.patch.object(clickhouse, 'query', self.query)
        patch.start()
        self.addCleanup(patch.stop)

    async def _clickhouse(
        self, sql: str, params: dict[str, typing.Any]
    ) -> list[dict[str, typing.Any]]:
        commits = [
            ('bbb2222' + '0' * 33, _at(29)),
            ('ccc3333' + '0' * 33, _at(30)),
        ]
        if 'FROM tags' in sql:
            return self.tags
        if 'authored_at FROM commits' in sql:
            return [{'sha': sha, 'authored_at': at} for sha, at in commits]
        if 'FROM pull_requests' not in sql:
            return [{'sha': sha, 'at': at} for sha, at in commits]
        self.pr_params = params
        return self.pr_rows

    def _row(self, **changes: typing.Any) -> dict[str, typing.Any]:
        return {
            'organization_id': self.org,
            'project_id': 'p1',
            'project_slug': 'client-lib',
            'tag': '1.2.0',
            'committish': 'ccc3333',
            'release_url': 'https://github.com/example/client-lib/r/1',
            'performed_by': 'person@example.com',
            'recorded_at': _at(30) + datetime.timedelta(hours=1),
            **changes,
        }

    async def _ticket(self, short_id: str, pr_url: str | None) -> None:
        ticket_id = uuid.uuid4()
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.tickets (id, organization_id, short_id,'
                ' title, description, origin_kind, origin_id, origin, owner,'
                ' assignee_kind, assignee, status)'
                " VALUES (%s, %s, %s, 't', 'd', 'human', 'x', %s,"
                " 'owner@example.com', 'person', 'owner@example.com', 'open')",
                (
                    ticket_id,
                    self.org,
                    short_id,
                    pg_json.Jsonb({'kind': 'human'}),
                ),
            )
            if pr_url is None:
                return
            await conn.execute(
                'INSERT INTO tickets.ticket_links (organization_id,'
                ' ticket_id, url, kind, added_by_kind, added_by)'
                " VALUES (%s, %s, %s, 'pull_request', 'human',"
                " 'owner@example.com')",
                (self.org, ticket_id, pr_url),
            )

    async def test_payload(self) -> None:
        url = 'https://github.com/example/client-lib/pull/42'
        self.pr_rows = [
            {
                'pr_number': 42,
                'title': 'Fix the parser (t-12)',
                'url': url,
                'author': 'octocat',
                'head_ref': 'feature/T-3-fix',
                'merged_by': 'hubot',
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
                'project_slug': 'client-lib',
                'version': '1.2.0',
                'sha': 'ccc3333',
                'previous_version': '1.1.0',
                'previous_sha': 'bbb2222' + '0' * 33,
                'performed_by': 'person@example.com',
                'release_url': 'https://github.com/example/client-lib/r/1',
                'pull_requests': [
                    {
                        'url': url,
                        'number': 42,
                        'title': 'Fix the parser (t-12)',
                        'branch': 'feature/T-3-fix',
                        'author': 'octocat',
                        'merged_by': 'hubot',
                        'ticket_keys': ['T-3', 'T-12', 'T-40'],
                    },
                ],
                'ticket_keys': ['T-3', 'T-12', 'T-40'],
            },
        )
        release_recorded.Output.model_validate(payload)
        self.assertEqual(
            (self.pr_params['since'], self.pr_params['until']),
            (_at(29), _at(30)),
        )

    async def test_unsynced_release_commit_ends_at_the_release(
        self,
    ) -> None:
        self.tags.append({'name': '1.3.0', 'sha': 'ddd4444' + '0' * 33})
        payload = await self.facts.payload(
            self._row(tag='1.3.0', committish='ddd4444')
        )
        self.assertEqual(payload['previous_version'], '1.2.0')
        self.assertEqual(
            (self.pr_params['since'], self.pr_params['until']),
            (_at(30), _at(30) + datetime.timedelta(hours=1)),
        )

    async def test_first_release_has_no_pull_requests(self) -> None:
        self.tags = self.tags[1:]
        payload = await self.facts.payload(self._row())
        self.assertIsNone(payload['previous_version'])
        self.assertIsNone(payload['previous_sha'])
        self.assertEqual(payload['pull_requests'], [])
        self.assertEqual(payload['ticket_keys'], [])

    async def test_clickhouse_failure_starts_without_them(self) -> None:
        self.query.side_effect = RuntimeError('down')
        payload = await self.facts.payload(self._row())
        self.assertIsNone(payload['previous_version'])
        self.assertEqual(payload['pull_requests'], [])


class AnnounceTestCase(_WorkflowTestCase):
    """:func:`release_trigger.announce` and the endpoint's gate, in the
    live graph."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.org_slug = f'rrt-org-{self.suffix}'
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        self.addAsyncCleanup(self._graph_cleanup)
        await self.graph.execute(
            'MERGE (o:Organization {{slug: {org}}}) SET o.id = {org_id}'
            ' RETURN o.id AS id',
            {'org': self.org_slug, 'org_id': self.org},
            ['id'],
        )
        self.payload = mock.AsyncMock(return_value=PAYLOAD)
        self.trigger = release_trigger.ReleaseTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            self.outbox,
            self.payload,
        )
        release_trigger.register(self.trigger)
        self.addCleanup(release_trigger.register, None)
        self.delivery = mock.AsyncMock(
            return_value=models.Delivery(deployable=False, releasable=True)
        )
        patch = mock.patch.object(
            project_deployments, '_project_delivery', self.delivery
        )
        patch.start()
        self.addCleanup(patch.stop)

    async def _graph_cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{slug: {org}}}) DETACH DELETE o'
            ' RETURN 1 AS ok',
            {'org': self.org_slug},
            ['ok'],
        )

    async def _announce(self, tag: str = '1.2.0') -> None:
        await project_deployments._announce_release(
            self.graph,
            org_slug=self.org_slug,
            project_id=self.project,
            project_slug='client-lib',
            tag=tag,
            committish='CCC3333DEADBEEF',
            release_url=None,
            performed_by='person@example.com',
        )

    async def test_library_release_starts_a_run(self) -> None:
        await self._activate()
        await self._announce()
        [run] = await self._runs()
        self.assertEqual(run['origin']['tag'], '1.2.0')
        self.assertEqual(await self._pending(), [])
        [call] = self.payload.await_args_list
        self.assertEqual(call.args[0]['committish'], 'ccc3333')

    async def test_cut_and_build_start_one_run(self) -> None:
        """Two announcements of one release start one run."""
        await self._activate()
        await self._announce()
        await self._announce()
        self.assertEqual(len(await self._runs()), 1)

    async def test_failed_start_keeps_the_row_for_the_sweep(self) -> None:
        await self._activate()
        self.payload.side_effect = RuntimeError('down')
        await self._announce()
        self.assertEqual(await self._runs(), [])
        self.assertEqual(len(await self._pending()), 1)

    async def test_deployable_project_writes_nothing(self) -> None:
        await self._activate()
        for deployable, releasable in ((True, False), (True, True)):
            self.delivery.return_value = models.Delivery(
                deployable=deployable, releasable=releasable
            )
            await self._announce()
        self.assertEqual(await self._runs(), [])
        self.assertEqual(await self._pending(), [])

    async def test_no_binding_writes_nothing(self) -> None:
        await self._announce()
        self.assertEqual(await self._pending(), [])
        self.payload.assert_not_awaited()

    async def test_failed_delivery_lookup_writes_nothing(self) -> None:
        await self._activate()
        self.delivery.side_effect = RuntimeError('graph down')
        await self._announce()
        self.assertEqual(await self._pending(), [])

    async def test_failed_outbox_write_is_logged(self) -> None:
        """The tag exists, so a failure does not fail the cut."""
        await self._activate()
        with (
            mock.patch.object(
                self.trigger, 'write', side_effect=RuntimeError('outbox')
            ),
            self.assertLogs(release_trigger.LOGGER, 'ERROR'),
        ):
            await self._announce()
        self.assertEqual(await self._pending(), [])
