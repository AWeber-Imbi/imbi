"""The ``org-purge`` maintenance operation against a live ClickHouse
and Postgres."""

import uuid
from unittest import mock

from apps.api.tests import support
from imbi.api import org_purge, settings
from imbi.api.maintenance import operations
from imbi.common import clickhouse, graph, relational

#: The first sort key column of each table whose sort key does not start
#: with the organization. Each org gets its own value, so that a
#: ReplacingMergeTree merge does not keep one row of the two.
_KEY_COLUMN = {
    'events': 'project_id',
    'operations_log': 'project_id',
    'pull_requests': 'project_id',
    'pull_request_reviews': 'project_id',
    'pull_request_review_requests': 'project_id',
    'score_history': 'project_id',
    'commits': 'project_id',
    'commit_drift': 'project_id',
    'tags': 'project_id',
    'maintenance_log': 'project_id',
    'scheduler_runs': 'task_id',
    'document_read_events': 'org_slug',
    'document_read_sessions': 'org_slug',
}

#: The time column of each table with a TTL. A row with the default
#: (1970) time can expire before the test reads it.
_TTL_COLUMN = {
    'maintenance_log': 'occurred_at',
    'email_audit': 'sent_at',
    'scheduler_runs': 'fired_at',
    'document_read_events': 'session_started_at',
    'document_read_sessions': 'started_at',
}


class OrgPurgeTestCase(support.LiveClickhouseTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await relational.initialize_deleted_organizations()
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        suffix = uuid.uuid4().hex
        self.deleted = f'purge-a-{suffix}'
        self.kept = f'purge-b-{suffix}'
        for org_id in (self.deleted, self.kept):
            await self._seed(org_id)
        self.addAsyncCleanup(org_purge.purge, self.kept)
        self.addAsyncCleanup(org_purge.purge, self.deleted)
        self.addAsyncCleanup(self._undelete)

    async def _undelete(self) -> None:
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM organizations.deleted WHERE organization_id = %s',
                (self.deleted,),
            )

    async def _seed(self, org_id: str) -> None:
        for table, column in org_purge.TABLES:
            values = {column: org_id}
            if table in _KEY_COLUMN:
                values[_KEY_COLUMN[table]] = f'{org_id}-key'
            names = list(values)
            selects = [f'{{{name}:String}}' for name in names]
            if table in _TTL_COLUMN:
                names.append(_TTL_COLUMN[table])
                selects.append('now64(3)')
            await clickhouse.command(
                f'INSERT INTO imbi.{table} ({", ".join(names)})'
                f' SELECT {", ".join(selects)}',
                values,
            )

    async def _counts(self, org_id: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        tables = [*org_purge.TABLES, ('score_latest', 'organization_id')]
        for table, column in tables:
            rows = await clickhouse.query(
                f'SELECT count() AS c FROM imbi.{table}'
                f' WHERE {column} = {{org_id:String}}',
                {'org_id': org_id},
            )
            counts[table] = int(rows[0]['c'])
        return counts

    async def _enumerate(self, grace_days: int) -> list[str]:
        with mock.patch.object(
            settings,
            'get_purge_settings',
            return_value=settings.Purge(grace_days=grace_days),
        ):
            return await operations.enumerate_org_purge(self.db)

    async def test_purges_after_the_grace_period(self) -> None:
        seeded = await self._counts(self.deleted)
        self.assertEqual(seeded, dict.fromkeys(seeded, 1))
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO organizations.deleted'
                ' (organization_id, deleted_at)'
                " VALUES (%s, NOW() - INTERVAL '10 days')",
                (self.deleted,),
            )

        # In the grace period: not due, and nothing changes.
        self.assertNotIn(self.deleted, await self._enumerate(30))
        self.assertEqual(seeded, await self._counts(self.deleted))

        # After it: due, and every row of the organization goes.
        self.assertIn(self.deleted, await self._enumerate(5))
        ctx = mock.Mock()
        outcome = await operations.execute_org_purge(
            self.db, mock.AsyncMock(), self.deleted, ctx=ctx
        )
        self.assertEqual(outcome, 'succeeded')
        self.assertEqual(
            ctx.log.record.call_args.kwargs['deleted'], len(seeded)
        )
        self.assertEqual(set((await self._counts(self.deleted)).values()), {0})
        self.assertEqual(seeded, await self._counts(self.kept))

        # Rows can arrive late, so it stays due until a run finds none.
        self.assertIsNone(await self._purged_at())
        self.assertIn(self.deleted, await self._enumerate(0))
        await self._seed(self.deleted)
        await operations.execute_org_purge(
            self.db, mock.AsyncMock(), self.deleted, ctx=ctx
        )
        self.assertEqual(
            ctx.log.record.call_args.kwargs['deleted'], len(seeded)
        )
        self.assertEqual(set((await self._counts(self.deleted)).values()), {0})
        self.assertIsNone(await self._purged_at())
        self.assertIn(self.deleted, await self._enumerate(0))
        await operations.execute_org_purge(
            self.db, mock.AsyncMock(), self.deleted, ctx=ctx
        )
        self.assertEqual(ctx.log.record.call_args.kwargs['deleted'], 0)
        self.assertIsNotNone(await self._purged_at())

        # A third run finds nothing to do.
        self.assertNotIn(self.deleted, await self._enumerate(0))
        self.assertEqual(await org_purge.purge(self.deleted), 0)
        self.assertEqual(seeded, await self._counts(self.kept))

    async def _purged_at(self) -> object:
        async with self.db.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT purged_at FROM organizations.deleted'
                ' WHERE organization_id = %s',
                (self.deleted,),
            )
            row = await cursor.fetchone()
        return row and row[0]
