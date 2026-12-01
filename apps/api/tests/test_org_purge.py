"""The ``org-purge`` maintenance operation against a live ClickHouse
and Postgres."""

import os
import typing
import unittest
import uuid
from unittest import mock

import psycopg

from imbi.api import org_purge
from imbi.api.maintenance import operations
from imbi.common import clickhouse, graph, relational
from imbi.common.clickhouse import client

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
    'document_read_events': 'org_slug',
    'document_read_sessions': 'org_slug',
}

#: The time column of each table with a TTL. A row with the default
#: (1970) time can expire before the test reads it.
_TTL_COLUMN = {
    'maintenance_log': 'occurred_at',
    'email_audit': 'sent_at',
    'document_read_events': 'session_started_at',
    'document_read_sessions': 'started_at',
}


class OrgPurgeTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The client binds to the loop that opened it; take a private
        # instance, as test_clickhouse_orgs does.
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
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
        self.addAsyncCleanup(self._sql, 'DELETE', None)

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def _sql(self, action: str, days: int | None) -> list[typing.Any]:
        """Mark the delete ``days`` ago, read the row, or delete it."""

        async def run(
            _execute: graph.CypherExecute,
            conn: psycopg.AsyncConnection[typing.Any],
        ) -> list[typing.Any]:
            if action == 'INSERT':
                await conn.execute(
                    'INSERT INTO organizations.deleted'
                    ' (organization_id, deleted_at)'
                    " VALUES (%s, NOW() - %s * INTERVAL '1 day')",
                    (self.deleted, days),
                )
                return []
            if action == 'DELETE':
                await conn.execute(
                    'DELETE FROM organizations.deleted'
                    ' WHERE organization_id = %s',
                    (self.deleted,),
                )
                return []
            cursor = await conn.execute(
                'SELECT purged_at FROM organizations.deleted'
                ' WHERE organization_id = %s',
                (self.deleted,),
            )
            return [row[0] for row in await cursor.fetchall()]

        return await self.db.locked_with_connection('test-org-purge', run)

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
        env = {'IMBI_ORGANIZATION_PURGE_GRACE_DAYS': str(grace_days)}
        with mock.patch.dict(os.environ, env):
            return await operations.enumerate_org_purge(self.db)

    async def test_purges_after_the_grace_period(self) -> None:
        seeded = await self._counts(self.deleted)
        self.assertEqual(seeded, dict.fromkeys(seeded, 1))
        await self._sql('INSERT', 10)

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
        self.assertIsNotNone((await self._sql('SELECT', None))[0])

        # A second run finds nothing to do.
        self.assertNotIn(self.deleted, await self._enumerate(0))
        self.assertEqual(await org_purge.purge(self.deleted), 0)
        self.assertEqual(seeded, await self._counts(self.kept))
