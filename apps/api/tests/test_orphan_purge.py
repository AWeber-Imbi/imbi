"""The ``orphan-purge`` maintenance operation against a live ClickHouse,
graph, and Postgres.

ClickHouse is shared by the test workers, so the test never uses a
grace period that another worker's rows can reach: it moves back only
the ``found_at`` of its own IDs.
"""

import uuid
from unittest import mock

from apps.api.tests import support
from imbi.api import memory, orphan_purge, settings
from imbi.api.maintenance import operations
from imbi.common import clickhouse, graph, relational

#: The time column of each table with a TTL. A row with the default
#: (1970) time can expire before the test reads it.
_TTL_COLUMN = {
    'maintenance_log': 'occurred_at',
    'document_read_events': 'session_started_at',
    'document_read_sessions': 'started_at',
}

#: Filled from ``score_history`` by its materialized view.
_FILLED = frozenset({'score_latest_org_data'})


class OrphanPurgeTestCase(support.LiveClickhouseTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await relational.initialize_deleted_organizations()
        await graph.initialize()
        await memory.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        suffix = uuid.uuid4().hex
        self.live = {
            'project': f'live-project-{suffix}',
            'document': f'live-document-{suffix}',
        }
        self.gone = {
            'project': f'gone-project-{suffix}',
            'document': f'gone-document-{suffix}',
        }
        self.blank_event = f'blank-{suffix}'
        await self.db.execute(
            'CREATE (:Project {{id: {project}, slug: {project},'
            ' name: {project}}})'
            ' CREATE (:Document {{id: {document}, title: {document}}})'
            ' RETURN 1 AS ok',
            self.live,
            ['ok'],
        )
        self.addAsyncCleanup(self._cleanup)
        for kind in orphan_purge.KINDS:
            for item_id in (self.live[kind.name], self.gone[kind.name]):
                await self._seed(kind, item_id)
        # A row with no project is not an orphan.
        await clickhouse.command(
            "INSERT INTO imbi.events (project_id, id) SELECT '', {id:String}",
            {'id': self.blank_event},
        )

    async def _cleanup(self) -> None:
        await self.db.execute(
            'MATCH (n) WHERE n.id IN [{project}, {document}]'
            ' DETACH DELETE n RETURN 1 AS ok',
            self.live,
            ['ok'],
        )
        for kind in orphan_purge.KINDS:
            await orphan_purge._delete(
                self.db, kind, [self.live[kind.name], self.gone[kind.name]]
            )
        await clickhouse.command(
            "DELETE FROM imbi.events WHERE project_id = ''"
            ' AND id = {id:String}',
            {'id': self.blank_event},
        )
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM organizations.orphans WHERE item_id = ANY(%s)',
                (list(self.gone.values()),),
            )

    async def _seed(self, kind: orphan_purge.Kind, item_id: str) -> None:
        for table in kind.tables:
            if table in _FILLED:
                continue
            names = [kind.column]
            selects = ['{id:String}']
            if table in _TTL_COLUMN:
                names.append(_TTL_COLUMN[table])
                selects.append('now64(3)')
            await clickhouse.command(
                f'INSERT INTO imbi.{table} ({", ".join(names)})'
                f' SELECT {", ".join(selects)}',
                {'id': item_id},
            )

    async def _counts(self, ids: dict[str, str]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for kind in orphan_purge.KINDS:
            for table in kind.tables:
                # Another worker's ClickHouse setup can insert the
                # states into a filled view again. FINAL merges them.
                final = ' FINAL' if table in _FILLED else ''
                rows = await clickhouse.query(
                    f'SELECT count() AS c FROM imbi.{table}{final}'
                    f' WHERE {kind.column} = {{id:String}}',
                    {'id': ids[kind.name]},
                )
                counts[f'{kind.name}:{table}'] = int(rows[0]['c'])
        return counts

    async def _purge(self) -> None:
        ctx = mock.Mock()
        with mock.patch.object(
            settings,
            'get_purge_settings',
            return_value=settings.Purge(grace_days=1),
        ):
            outcome = await operations.execute_orphan_purge(
                self.db, mock.AsyncMock(), 'all', ctx=ctx
            )
        self.assertEqual(outcome, 'succeeded')

    async def test_purges_orphans_after_the_grace_period(self) -> None:
        live = await self._counts(self.live)
        gone = await self._counts(self.gone)
        self.assertNotIn(0, live.values())
        self.assertNotIn(0, gone.values())

        # The first run only records the orphans.
        await self._purge()
        self.assertEqual(gone, await self._counts(self.gone))

        # After the grace period, their rows go, and no other rows.
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'UPDATE organizations.orphans'
                " SET found_at = NOW() - INTERVAL '2 days'"
                ' WHERE item_id = ANY(%s)',
                (list(self.gone.values()),),
            )
        await self._purge()
        self.assertEqual(set((await self._counts(self.gone)).values()), {0})
        self.assertEqual(live, await self._counts(self.live))
        rows = await clickhouse.query(
            "SELECT count() AS c FROM imbi.events WHERE project_id = ''"
            ' AND id = {id:String}',
            {'id': self.blank_event},
        )
        self.assertEqual(rows[0]['c'], 1)

        # A second run changes nothing, and forgets the purged IDs.
        await self._purge()
        self.assertEqual(live, await self._counts(self.live))
        async with self.db.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT item_id FROM organizations.orphans'
                ' WHERE item_id = ANY(%s)',
                (list(self.gone.values()),),
            )
            self.assertEqual([], await cursor.fetchall())
