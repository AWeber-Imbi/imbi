"""Tests for the duplicate check before a unique index is created."""

import unittest
from unittest import mock

from imbi.common.graph import initializer

SCHEMATA = {
    'vlabel_indexes': [
        {'vlabel': 'AIModel', 'attributes': ['slug'], 'unique': True},
    ],
}


def cursor(index_exists: bool, duplicates: list[tuple[object, ...]]):
    cur = mock.AsyncMock()
    cur.fetchone.return_value = (1,) if index_exists else None
    cur.fetchall.return_value = duplicates
    return cur


def executed(cur: mock.AsyncMock) -> list[str]:
    return [str(call.args[0]) for call in cur.execute.await_args_list]


class UniqueIndexTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_existing_index_skips_the_scan(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        await initializer._create_vlabel_indexes(cur, 'imbi', SCHEMATA)
        self.assertFalse(any('GROUP BY' in q for q in executed(cur)))
        self.assertTrue(any('CREATE' in q for q in executed(cur)))

    async def test_new_index_without_duplicates_is_created(self) -> None:
        cur = cursor(index_exists=False, duplicates=[])
        await initializer._create_vlabel_indexes(cur, 'imbi', SCHEMATA)
        queries = executed(cur)
        self.assertTrue(any('GROUP BY' in q for q in queries))
        self.assertTrue(any('CREATE' in q for q in queries))

    async def test_duplicates_stop_with_a_clear_message(self) -> None:
        cur = cursor(index_exists=False, duplicates=[('"default-chat"', 2)])
        with self.assertRaisesRegex(
            RuntimeError, r'aimodel_slug_unique_idx.*default-chat.*2 rows'
        ):
            await initializer._create_vlabel_indexes(cur, 'imbi', SCHEMATA)
        self.assertFalse(any('CREATE' in q for q in executed(cur)))

    async def test_nulls_not_distinct(self) -> None:
        schemata = {
            'vlabel_indexes': [
                {
                    'vlabel': 'Prompt',
                    'attributes': ['org_id', 'slug'],
                    'unique': True,
                    'nulls_not_distinct': True,
                },
            ],
        }
        cur = cursor(index_exists=True, duplicates=[])
        await initializer._create_vlabel_indexes(cur, 'imbi', schemata)
        (create,) = [q for q in executed(cur) if 'CREATE' in q]
        self.assertIn("SQL(' NULLS NOT DISTINCT')", create)


ORG_SCHEMATA = {
    'vlabel_indexes': [
        {'vlabel': 'Tag', 'attributes': ['slug']},
        {'vlabel': 'Tag', 'attributes': ['org_id', 'slug'], 'unique': True},
        {
            'vlabel': 'Environment',
            'attributes': ['org_id', 'slug'],
            'unique': True,
        },
    ],
}


class BackfillOrgIdTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_existing_index_skips_the_backfill(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        await initializer._backfill_org_id(cur, 'imbi', ORG_SCHEMATA)
        self.assertFalse(any('cypher' in q for q in executed(cur)))

    async def test_missing_index_runs_the_backfill(self) -> None:
        cur = cursor(index_exists=False, duplicates=[])
        await initializer._backfill_org_id(cur, 'imbi', ORG_SCHEMATA)
        queries = [q for q in executed(cur) if 'SET n.org_id' in q]
        self.assertEqual(len(queries), 2)
        self.assertTrue(any("SQL('Tag')" in q for q in queries))
        self.assertTrue(any("SQL('Environment')" in q for q in queries))

    async def test_service_accounts_use_their_membership(self) -> None:
        cur = cursor(index_exists=False, duplicates=[])
        schemata = {
            'vlabel_indexes': [
                {
                    'vlabel': 'ServiceAccount',
                    'attributes': ['org_id', 'slug'],
                    'unique': True,
                },
            ],
        }
        await initializer._backfill_org_id(cur, 'imbi', schemata)
        (query,) = [q for q in executed(cur) if 'SET n.org_id' in q]
        self.assertIn('MEMBER_OF', query)
        self.assertIn("Literal('imbi-scheduler')", query)


class DropRetiredIndexesTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_each_retired_index_is_dropped(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        await initializer._drop_retired_indexes(
            cur, 'imbi', {'retired_indexes': ['mcpserver_slug_unique_idx']}
        )
        self.assertEqual(
            executed(cur),
            [
                "Composed([SQL('DROP INDEX IF EXISTS '), Identifier('imbi'),"
                " SQL('.'), Identifier('mcpserver_slug_unique_idx')])"
            ],
        )


class CreateGinIndexesTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_each_label_gets_a_gin_index(self) -> None:
        cur = cursor(index_exists=False, duplicates=[])
        await initializer._create_gin_indexes(
            cur, 'imbi', {'vlabel_gin_indexes': ['TokenMetadata']}
        )
        self.assertEqual(
            executed(cur),
            [
                "Composed([SQL('CREATE INDEX IF NOT EXISTS '),"
                " Identifier('tokenmetadata_properties_gin'), SQL(' ON '),"
                " Identifier('imbi'), SQL('.'), Identifier('TokenMetadata'),"
                " SQL(' USING gin (properties ag_catalog.gin_agtype_ops)')])"
            ],
        )

    async def test_schemata_labels_exist(self) -> None:
        schemata = initializer.tomllib.loads(
            (
                initializer.pathlib.Path(initializer.__file__).parent
                / 'schemata.toml'
            ).read_text()
        )
        labels = set(schemata['vlabels']['name'])
        self.assertLessEqual(set(schemata['vlabel_gin_indexes']), labels)


CRON_SCHEMATA = {
    'cron_jobs': [
        {
            'name': 'cleanup',
            'schedule': '17 4 * * *',
            'command': 'DELETE FROM {schema}."TokenMetadata"',
        },
    ],
}


class ScheduleCronJobsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_jobs_are_scheduled_by_name(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        with mock.patch.object(
            initializer.sql.Identifier, 'as_string', return_value='"imbi"'
        ):
            await initializer._schedule_cron_jobs(cur, 'imbi', CRON_SCHEMATA)
        call = cur.execute.await_args_list[-1]
        self.assertEqual(call.args[0], 'SELECT cron.schedule(%s, %s, %s)')
        self.assertEqual(
            call.args[1],
            ('cleanup', '17 4 * * *', 'DELETE FROM "imbi"."TokenMetadata"'),
        )

    async def test_role_without_privilege_schedules_nothing(self) -> None:
        cur = cursor(index_exists=False, duplicates=[])
        with self.assertLogs(initializer.LOGGER, 'WARNING'):
            await initializer._schedule_cron_jobs(cur, 'imbi', CRON_SCHEMATA)
        self.assertFalse(any('cron.schedule(%s' in q for q in executed(cur)))

    async def test_role_without_schema_usage_schedules_nothing(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        cur.execute.side_effect = (
            initializer.psycopg.errors.InsufficientPrivilege()
        )
        with self.assertLogs(initializer.LOGGER, 'WARNING'):
            await initializer._schedule_cron_jobs(cur, 'imbi', CRON_SCHEMATA)
        cur.execute.assert_awaited_once()

    async def test_no_jobs_runs_no_query(self) -> None:
        cur = cursor(index_exists=True, duplicates=[])
        await initializer._schedule_cron_jobs(cur, 'imbi', {})
        cur.execute.assert_not_awaited()


class InitializeLockTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_ddl_runs_under_an_advisory_lock(self) -> None:
        """Services that start together must not race on the DDL.

        Concurrent ``CREATE OR REPLACE FUNCTION`` fails with "tuple
        concurrently updated" (IMBI-5Q).
        """
        calls: list[str] = []
        conn = mock.AsyncMock()
        conn.__aenter__.return_value = conn
        conn.execute.side_effect = lambda q, *a: calls.append(str(q))
        conn.cursor = mock.MagicMock()
        steps = [
            '_create_extensions',
            '_create_graph',
            '_create_vlabels',
            '_backfill_org_id',
            '_drop_retired_indexes',
            '_create_vlabel_indexes',
            '_create_embeddings_table',
            '_create_functions',
            '_schedule_cron_jobs',
        ]
        with (
            mock.patch.object(
                initializer.psycopg.AsyncConnection,
                'connect',
                new=mock.AsyncMock(return_value=conn),
            ),
            mock.patch.multiple(
                initializer,
                **{
                    name: mock.AsyncMock(
                        side_effect=lambda *a, n=name: calls.append(n)
                    )
                    for name in steps
                },
            ),
        ):
            await initializer.initialize()
        locks = [i for i, q in enumerate(calls) if 'advisory_lock' in q]
        self.assertTrue(locks, calls)
        self.assertLess(locks[0], calls.index('_create_extensions'))
