"""``scheduler_orgs.backfill`` against a live Postgres, graph and
ClickHouse."""

import json
import os
import typing
import unittest
import uuid
from unittest import mock

from psycopg import sql

from imbi.api import scheduler_orgs
from imbi.common import clickhouse, graph
from imbi.common.clickhouse import client


class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The client binds to the loop that opened it; take a private
        # instance, as test_clickhouse_orgs does.
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        suffix = uuid.uuid4().hex[:10]
        self.org = f'sched-org-{suffix}'
        await self.db.execute(
            'CREATE (:Organization {{id: {org}, slug: {org}, name: {org}}})'
            ' RETURN 1 AS ok',
            {'org': self.org},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (o:Organization {{id: {org}}}) DETACH DELETE o'
            ' RETURN 1 AS ok',
            {'org': self.org},
            ['ok'],
        )
        # Only the columns that the backfill reads, in a schema of this
        # case, as IMBI_SCHEDULER_SCHEMA names it.
        self.schema = f'sched_{suffix}'
        self.enterContext(
            mock.patch.dict(os.environ, {'IMBI_SCHEDULER_SCHEMA': self.schema})
        )
        async with self.db.pool.connection() as conn:
            await conn.execute(
                sql.SQL(
                    'CREATE SCHEMA {schema};'
                    ' CREATE TABLE {tasks} (id UUID, slug TEXT,'
                    ' organization TEXT, organization_id TEXT,'
                    ' target JSONB)'
                ).format(
                    schema=sql.Identifier(self.schema),
                    tasks=sql.Identifier(self.schema, 'tasks'),
                )
            )
        self.addAsyncCleanup(self._drop_schema)
        self.ids = {
            name: uuid.uuid4()
            for name in (
                'by-task',
                'by-target',
                'none',
                'gone',
                'done',
                'prefixed',
                'global',
                'system',
            )
        }

    async def _drop_schema(self) -> None:
        async with self.db.pool.connection() as conn:
            await conn.execute(
                sql.SQL('DROP SCHEMA {} CASCADE').format(
                    sql.Identifier(self.schema)
                )
            )

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def _insert(
        self,
        slug: str,
        organization: str | None,
        target_org: str | None,
        organization_id: str | None = None,
    ) -> None:
        async with self.db.pool.connection() as conn:
            await conn.execute(
                sql.SQL(
                    'INSERT INTO {tasks} VALUES (%s, %s, %s, %s,'
                    " jsonb_build_object('organization', %s::text))"
                ).format(tasks=sql.Identifier(self.schema, 'tasks')),
                (
                    self.ids[slug],
                    slug,
                    organization,
                    organization_id,
                    target_org,
                ),
            )

    async def _insert_target(
        self, slug: str, organization: str | None, target: dict[str, str]
    ) -> None:
        async with self.db.pool.connection() as conn:
            await conn.execute(
                sql.SQL(
                    'INSERT INTO {tasks} VALUES (%s, %s, %s, NULL, %s)'
                ).format(tasks=sql.Identifier(self.schema, 'tasks')),
                (self.ids[slug], slug, organization, json.dumps(target)),
            )

    async def _targets(self) -> dict[str, tuple[str | None, typing.Any]]:
        async with self.db.pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL('SELECT slug, organization, target FROM {}').format(
                    sql.Identifier(self.schema, 'tasks')
                )
            )
            return {
                row[0]: (row[1], row[2]) for row in await cursor.fetchall()
            }

    async def _stored(self) -> dict[str, str | None]:
        async with self.db.pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL('SELECT slug, organization_id FROM {tasks}').format(
                    tasks=sql.Identifier(self.schema, 'tasks')
                )
            )
            return {row[0]: row[1] for row in await cursor.fetchall()}

    async def test_fills_tasks_and_their_runs(self) -> None:
        await self._insert('by-task', self.org, None)
        await self._insert('by-target', 'other-slug', self.org)
        await self._insert('none', None, None)
        await self._insert('gone', 'no-such-org', None)
        await self._insert('done', None, None, organization_id='kept')
        await clickhouse.command(
            'INSERT INTO imbi.scheduler_runs (run_id, task_id, task_slug,'
            ' fired_at, state, target_kind, target_summary)'
            ' VALUES ({a:String}, {a:String}, {s:String}, now64(3),'
            " 'succeeded', 'api', 'x')",
            {'a': str(self.ids['by-task']), 's': 'by-task'},
        )

        changed = await scheduler_orgs.backfill(self.db)

        self.assertEqual(
            {
                'by-task': self.org,
                'by-target': self.org,
                'none': None,
                'gone': None,
                'done': 'kept',
            },
            await self._stored(),
        )
        rows = await clickhouse.query(
            'SELECT organization_id FROM imbi.scheduler_runs FINAL'
            ' WHERE task_id = {a:String}',
            {'a': str(self.ids['by-task'])},
        )
        self.assertEqual([self.org], [r['organization_id'] for r in rows])
        self.assertEqual(3, changed)
        self.assertEqual(0, await scheduler_orgs.backfill(self.db))

    async def test_moves_the_target_organization_and_strips_the_prefix(
        self,
    ) -> None:
        api = {'kind': 'api', 'method': 'GET'}
        await self._insert_target(
            'prefixed',
            'other-slug',
            {
                **api,
                'organization': self.org,
                'path': f'/organizations/{self.org}/projects/',
            },
        )
        await self._insert_target(
            'global',
            self.org,
            {
                'kind': 'api',
                'method': 'POST',
                'path': '/maintenance/operations/cve-sync/run',
            },
        )
        # A system task has no organization: its path stays as it is.
        await self._insert_target(
            'system',
            None,
            {**api, 'path': f'/organizations/{self.org}/projects/'},
        )

        with self.assertLogs('imbi.api.scheduler_orgs', 'WARNING') as logs:
            await scheduler_orgs.backfill(self.db)

        self.assertEqual(
            {
                'prefixed': (self.org, {**api, 'path': '/projects/'}),
                'global': (
                    self.org,
                    {
                        'kind': 'api',
                        'method': 'POST',
                        'path': '/maintenance/operations/cve-sync/run',
                    },
                ),
                'system': (
                    None,
                    {**api, 'path': f'/organizations/{self.org}/projects/'},
                ),
            },
            await self._targets(),
        )
        unrunnable = [m for m in logs.output if 'no imbi-api route' in m]
        self.assertEqual(1, len(unrunnable))
        self.assertIn("'global'", unrunnable[0])


class RunsUnderOrganizationTestCase(unittest.TestCase):
    def test_matches_the_routes_of_an_organization(self) -> None:
        check = scheduler_orgs.runs_under_organization
        self.assertTrue(check('GET', '/projects/'))
        self.assertTrue(check('GET', '/projects'))
        self.assertTrue(check('POST', '/tickets/'))
        self.assertFalse(check('POST', '/maintenance/operations/x/run'))
        self.assertFalse(check('DELETE', '/no-such-route'))
        # A template is not checked.
        self.assertTrue(check('GET', '/{{ task.slug }}'))
