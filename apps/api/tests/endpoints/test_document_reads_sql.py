"""The read-analytics SQL, executed against a live ClickHouse.

Every other test in this suite mocks ClickHouse, which cannot catch a query
the server refuses to analyze. ``_SESSION_AGGREGATE_SQL`` shipped with an
inner alias shadowing the ``argMax`` ordering column, so the finalizer raised
``ILLEGAL_AGGREGATION`` on every call and ``document_read_sessions`` stayed
empty -- with the failure swallowed by the finalizer's own except/log. These
run each statement with a session id that matches nothing: both errors are
raised at analysis time, so an invalid query still fails while a valid one
writes nothing.

The same class of bug then shipped a second time, in
``document_analytics._DEDUPED_SESSIONS``: every ``argMax(x, finalized_at) AS
x`` shadowed the source column ``x``, and the filters constraining four of
them sat in the same scope, so the server read them as aggregates in WHERE.
Every analytics endpoint answered 503 and the readership UI, which hides
itself when the request fails, showed nothing at all. So the analytics
statements are executed here too, against filters that match no document.
"""

import datetime
import unittest
import uuid

from apps.api.tests import support
from imbi.api import document_orgs
from imbi.api.endpoints import _document_reads, document_analytics
from imbi.common import clickhouse, graph, iggy
from imbi.common.clickhouse import client


class ReadAnalyticsSqlTestCase(unittest.IsolatedAsyncioTestCase):
    """Executes the finalizer and reaper SQL for real."""

    async def asyncSetUp(self) -> None:
        # ``Clickhouse`` is a process-wide singleton and its client binds to
        # the loop that opened it, while IsolatedAsyncioTestCase gives each
        # test method its own loop. An earlier test in the same session may
        # have left the singleton connected, in which case ``initialize()``
        # is a no-op and the first request here dies on that dead loop. Take
        # a private instance instead, and hand the old one back afterwards.
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def test_analytics_sql_is_valid(self) -> None:
        """The finalizer and reaper queries both analyze and run."""
        aggregates = await clickhouse.query(
            _document_reads._SESSION_AGGREGATE_SQL,
            {'session_ids': ['no-such-session']},
        )
        self.assertEqual([], aggregates)
        scoped = await clickhouse.query(
            _document_reads._SCOPED_SESSION_AGGREGATE_SQL,
            {
                'session_ids': ['no-such-session'],
                'org_slug': 'no-such-org',
                'org_id': 'no-such-org-id',
                'document_id': 'no-such-document',
                'principal': 'nobody@example.com',
            },
        )
        self.assertEqual([], scoped)
        stale = await clickhouse.query(
            _document_reads._STALE_SESSION_SQL,
            {
                'idle_seconds': _document_reads.SESSION_IDLE_TIMEOUT_SECONDS,
                'lookback_hours': _document_reads.SWEEP_LOOKBACK_HOURS,
                'batch': 1,
            },
        )
        self.assertIsInstance(stale, list)

    async def test_document_analytics_sql_is_valid(self) -> None:
        """Every per-document analytics statement analyzes and runs.

        Built through the same helpers the endpoints use, so a filter that
        collides with a dedup alias fails here the way it fails in
        production rather than passing against a mock.
        """
        params = {
            'org_slug': 'no-such-org',
            'org_id': 'no-such-org-id',
            'document_id': 'no-such-document',
            'surface': 'web',
            'author': 'nobody@example.com',
        }
        source = document_analytics._session_source(
            document_analytics._document_filters('web', include_self=False)
        )
        # ``surface='all'`` drops the surface filter, the one shape the
        # default arguments never exercise.
        all_surfaces = document_analytics._session_source(
            document_analytics._document_filters('all', include_self=False)
        )
        trend_source = document_analytics._session_source(
            document_analytics._document_filters('web', include_self=False)
            + ' AND started_at > now() - INTERVAL {trend_days:UInt32} DAY'
        )

        summary = await clickhouse.query(
            document_analytics._SUMMARY_SQL.format(source=source), params
        )
        # An unfiltered aggregate returns its one all-zero row.
        self.assertEqual(1, len(summary))
        # ``quantileIf`` over zero rows is NaN, which ``int()`` refuses.
        self.assertEqual(0, summary[0]['median_engaged_ms'])
        self.assertEqual(0, summary[0]['p90_engaged_ms'])
        self.assertEqual(
            [],
            await clickhouse.query(
                document_analytics._SURFACE_SQL.format(source=all_surfaces),
                params,
            ),
        )
        self.assertEqual(
            [],
            await clickhouse.query(
                document_analytics._TREND_SQL.format(source=trend_source),
                {**params, 'trend_days': 90},
            ),
        )
        self.assertEqual(
            [],
            await clickhouse.query(
                document_analytics._READERS_SQL.format(
                    source=source, having=''
                ),
                {**params, 'row_limit': 26},
            ),
        )

    async def test_org_analytics_sql_is_valid(self) -> None:
        """The org report's statements analyze and run, every mode."""
        params = {
            'org_slug': 'no-such-org',
            'org_id': 'no-such-org-id',
            'surface': 'web',
            'row_limit': 25,
            'stale_days': 90,
        }
        source = document_analytics._session_source(
            _document_reads.ORG_FILTER
            + document_analytics._surface_filter('web')
        )
        stale_having = (
            'HAVING last_read_at < now() - INTERVAL {stale_days:UInt32} DAY'
        )
        for mode, order in document_analytics._ORG_ORDER.items():
            with self.subTest(mode=mode):
                sql = document_analytics._ORG_SQL.format(
                    source=source,
                    having=stale_having if mode == 'stale' else '',
                    order=order,
                )
                self.assertEqual([], await clickhouse.query(sql, params))
        # ``never-read`` takes a different path entirely.
        self.assertEqual(
            [],
            await clickhouse.query(
                document_analytics._READ_DOCUMENT_IDS_SQL.format(
                    org_filter=_document_reads.ORG_FILTER,
                    surface_filter=document_analytics._surface_filter('web'),
                ),
                params,
            ),
        )

    async def test_reaper_repairs_a_partial_finalization(self) -> None:
        """A finalized row short of the last beat is swept again.

        Heartbeats reach ClickHouse through Iggy, so a session finalized
        by its own final flush routinely misses the beats the sink had
        not drained yet. The reaper is what repairs that, so it has to
        select on "finalized through the last beat" rather than on "has
        a row at all" -- the latter makes the shortfall permanent.
        """
        now = datetime.datetime.now(datetime.UTC)
        last_beat = now - datetime.timedelta(minutes=10)
        started = now - datetime.timedelta(minutes=20)
        partial, covered, unfinalized = (
            f'sql-test-{uuid.uuid4()}' for _ in range(3)
        )

        with support.sink_to_clickhouse():
            await iggy.publish(
                'document_read_events',
                'documents',
                [
                    _document_reads.DocumentReadEventRow(
                        org_slug='sql-test',
                        document_id='doc',
                        session_id=session_id,
                        seq=1,
                        principal='nobody@example.com',
                        surface='web',
                        project_id='',
                        document_version=1,
                        estimated_read_ms=1000,
                        session_started_at=started,
                        recorded_at=last_beat,
                        engaged_ms=1000,
                        max_scroll_pct=50,
                        clamped=0,
                        is_final=1,
                        org_id='',
                    )
                    for session_id in (partial, covered, unfinalized)
                ],
            )
            await iggy.publish(
                'document_read_sessions',
                'documents',
                [
                    _document_reads.DocumentReadSessionRow(
                        org_slug='sql-test',
                        document_id='doc',
                        session_id=session_id,
                        principal='nobody@example.com',
                        surface='web',
                        project_id='',
                        document_version=1,
                        started_at=started,
                        ended_at=ended_at,
                        engaged_ms=1000,
                        max_scroll_pct=50,
                        is_view=1,
                        is_read=0,
                        finalized_at=now,
                        org_id='',
                    )
                    for session_id, ended_at in (
                        # Finalized before the last beat landed in the sink.
                        (partial, last_beat - datetime.timedelta(seconds=30)),
                        (covered, last_beat),
                    )
                ],
            )

        rows = await clickhouse.query(
            _document_reads._STALE_SESSION_SQL,
            {
                'idle_seconds': _document_reads.SESSION_IDLE_TIMEOUT_SECONDS,
                'lookback_hours': _document_reads.SWEEP_LOOKBACK_HOURS,
                'batch': 10_000,
            },
        )
        swept = {row['session_id'] for row in rows}
        self.assertIn(partial, swept)
        self.assertIn(unfinalized, swept)
        self.assertNotIn(covered, swept)


def _session(
    org_slug: str, org_id: str, document_id: str
) -> _document_reads.DocumentReadSessionRow:
    now = datetime.datetime.now(datetime.UTC)
    return _document_reads.DocumentReadSessionRow(
        org_slug=org_slug,
        document_id=document_id,
        session_id=f'org-test-{uuid.uuid4()}',
        principal='nobody@example.com',
        surface='web',
        project_id='',
        document_version=1,
        started_at=now,
        ended_at=now,
        engaged_ms=10_000,
        max_scroll_pct=90,
        is_view=1,
        is_read=1,
        finalized_at=now,
        org_id=org_id,
    )


class OrgIdTestCase(unittest.IsolatedAsyncioTestCase):
    """Rows are read by ``org_id``, and by ``org_slug`` when they have
    none, and the backfill fills ``org_id`` in."""

    async def asyncSetUp(self) -> None:
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        s = uuid.uuid4().hex[:10]
        self.slug, self.org_id = f'oid-{s}', f'oid-id-{s}'

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def test_reads_old_rows_by_slug(self) -> None:
        with support.sink_to_clickhouse():
            await iggy.publish(
                'document_read_sessions',
                'documents',
                [
                    # Written before the column: no org_id, the slug.
                    _session(self.slug, '', 'old'),
                    # Written after the org was renamed.
                    _session('renamed', self.org_id, 'new'),
                    # Another org that had the same slug once.
                    _session(self.slug, 'other-org', 'foreign'),
                ],
            )
        read = await document_analytics._read_document_ids(
            self.slug, self.org_id, 'web'
        )
        self.assertEqual({'old', 'new'}, read)

    async def test_backfill_fills_org_id(self) -> None:
        await graph.initialize()
        db = graph.Graph()
        await db.open()
        self.addAsyncCleanup(db.close)
        await db.execute(
            'CREATE (:Organization {{id: {org_id}, slug: {slug},'
            ' name: {slug}}}) RETURN 1 AS ok',
            {'org_id': self.org_id, 'slug': self.slug},
            ['ok'],
        )
        self.addAsyncCleanup(
            db.execute,
            'MATCH (o:Organization {{id: {org_id}}}) DETACH DELETE o'
            ' RETURN 1 AS ok',
            {'org_id': self.org_id},
            ['ok'],
        )
        session = _session(self.slug, '', 'doc')
        with support.sink_to_clickhouse():
            await iggy.publish(
                'document_read_sessions', 'documents', [session]
            )

        async def org_ids() -> list[dict[str, str]]:
            return await clickhouse.query(
                'SELECT org_id FROM imbi.document_read_sessions'
                ' WHERE session_id = {session_id:String}',
                {'session_id': session.session_id},
            )

        filled = [{'org_id': self.org_id}]
        self.assertGreaterEqual(await document_orgs.clickhouse_backfill(db), 1)
        self.assertEqual(filled, await org_ids())
        # A second run changes nothing of these rows.
        await document_orgs.clickhouse_backfill(db)
        self.assertEqual(filled, await org_ids())

    async def test_session_across_a_rename_is_one_row(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        session_id = f'org-test-{uuid.uuid4()}'
        with support.sink_to_clickhouse():
            await iggy.publish(
                'document_read_events',
                'documents',
                [
                    _document_reads.DocumentReadEventRow(
                        org_slug=slug,
                        document_id='doc',
                        session_id=session_id,
                        seq=seq,
                        principal='nobody@example.com',
                        surface='web',
                        project_id='',
                        document_version=1,
                        estimated_read_ms=1000,
                        session_started_at=now,
                        recorded_at=now + datetime.timedelta(seconds=seq),
                        engaged_ms=4000,
                        max_scroll_pct=50,
                        clamped=0,
                        is_final=0,
                        org_id=self.org_id,
                    )
                    for seq, slug in ((1, self.slug), (2, 'renamed'))
                ],
            )
        rows = await clickhouse.query(
            _document_reads._SESSION_AGGREGATE_SQL,
            {'session_ids': [session_id]},
        )
        self.assertEqual(1, len(rows))
        self.assertEqual('renamed', rows[0]['org_slug'])
        self.assertEqual(8000, int(rows[0]['engaged_ms']))

    async def test_legacy_row_and_rename_in_one_session(self) -> None:
        """A legacy row with the old slug counts in both aggregates."""
        now = datetime.datetime.now(datetime.UTC)
        session_id = f'org-test-{uuid.uuid4()}'
        with support.sink_to_clickhouse():
            await iggy.publish(
                'document_read_events',
                'documents',
                [
                    _document_reads.DocumentReadEventRow(
                        org_slug=slug,
                        document_id='doc',
                        session_id=session_id,
                        seq=seq,
                        principal='nobody@example.com',
                        surface='web',
                        project_id='',
                        document_version=1,
                        estimated_read_ms=1000,
                        session_started_at=now,
                        recorded_at=now + datetime.timedelta(seconds=seq),
                        engaged_ms=4000,
                        max_scroll_pct=50,
                        clamped=0,
                        is_final=0,
                        org_id=org_id,
                    )
                    # Before the upgrade, then after a rename.
                    for seq, slug, org_id in (
                        (1, self.slug, ''),
                        (2, 'renamed', self.org_id),
                    )
                ],
            )
        scope = {
            'org_slug': 'renamed',
            'org_id': self.org_id,
            'document_id': 'doc',
            'principal': 'nobody@example.com',
        }
        for name, sql, params in (
            ('unscoped', _document_reads._SESSION_AGGREGATE_SQL, {}),
            ('scoped', _document_reads._SCOPED_SESSION_AGGREGATE_SQL, scope),
        ):
            with self.subTest(name):
                rows = await clickhouse.query(
                    sql, {'session_ids': [session_id], **params}
                )
                self.assertEqual(1, len(rows))
                self.assertEqual(self.org_id, rows[0]['org_id'])
                self.assertEqual(8000, int(rows[0]['engaged_ms']))
        # Another organization does not finalize the session.
        other = {**scope, 'org_slug': 'other', 'org_id': 'other-org'}
        self.assertEqual(
            [],
            await clickhouse.query(
                _document_reads._SCOPED_SESSION_AGGREGATE_SQL,
                {'session_ids': [session_id], **other},
            ),
        )
