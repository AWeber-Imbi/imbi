"""Store tests.

These run against the live Postgres that `root:services` boots, in a
dedicated schema so they cannot disturb a real deployment.
"""

import asyncio
import datetime
import os
import typing
import unittest.mock
import uuid

import psycopg
from psycopg import rows, sql

from apps.scheduler.tests import helpers
from imbi.common import pauses, relational
from imbi.scheduler import models, store, system_tasks, triggers
from imbi.scheduler.store import initializer
from imbi.scheduler.store import tasks as tasks_repo

TEST_SCHEMA = 'scheduler_test'
#: A task of no organization and a task of an organization, for the
#: writes that match the organization ID of the task.
ORGANIZATION_IDS = (None, 'org-a')


def utc(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=datetime.UTC)


class StoreTestCase(helpers.TestCase):
    """Base case owning the schema and a pool."""

    pool: store.Pool
    tasks: tasks_repo.Tasks

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        os.environ['IMBI_SCHEDULER_SCHEMA'] = TEST_SCHEMA
        await initializer.initialize()
        self.pool = store.create_pool()
        await self.pool.open()
        self.tasks = tasks_repo.Tasks(self.pool, schema=TEST_SCHEMA)
        await self._truncate()

    async def asyncTearDown(self) -> None:
        await self.pool.close()
        os.environ.pop('IMBI_SCHEDULER_SCHEMA', None)
        await super().asyncTearDown()

    async def _truncate(self) -> None:
        # DELETE, not TRUNCATE: the preloaded AGE hook fails a TRUNCATE
        # with "schema ag_catalog does not exist" until a graph test has
        # created the extension, so a run without one failed here.
        async with self.pool.connection() as conn:
            for table in ('tasks', 'run_leases'):
                await conn.execute(
                    sql.SQL('DELETE FROM {table}').format(
                        table=sql.Identifier(TEST_SCHEMA, table)
                    )
                )

    async def _column_value(
        self,
        task_id: uuid.UUID,
        column: str,
        *,
        table: str = 'tasks',
        key: str = 'id',
    ) -> typing.Any:
        """Return one column of one row, by key.

        Composed rather than interpolated, per this member's SQL convention:
        every identifier goes through ``sql.Identifier``, including in tests.
        """
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=rows.dict_row) as cursor:
                await cursor.execute(
                    sql.SQL(
                        'SELECT {col} FROM {table} WHERE {key} = %s'
                    ).format(
                        col=sql.Identifier(column),
                        table=sql.Identifier(TEST_SCHEMA, table),
                        key=sql.Identifier(key),
                    ),
                    (task_id,),
                )
                row = await cursor.fetchone()
        assert row is not None
        return row[column]

    async def _lease_rows(self, task_id: uuid.UUID) -> list[uuid.UUID]:
        """Return the run_ids of `task_id`'s outstanding execution leases."""
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                sql.SQL(
                    'SELECT run_id FROM {table} WHERE task_id = %s'
                ).format(table=sql.Identifier(TEST_SCHEMA, 'run_leases')),
                (task_id,),
            )
            found = await cursor.fetchall()
        return [row['run_id'] for row in found]


class InitializerTests(StoreTestCase):
    async def test_initialize_is_idempotent(self) -> None:
        await initializer.initialize()
        await initializer.initialize()
        async with self.pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    'SELECT COUNT(*) FROM information_schema.tables'
                    ' WHERE table_schema = %s AND table_name = %s',
                    (TEST_SCHEMA, 'tasks'),
                )
                row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(1, row[0])

    async def test_restores_a_dropped_column(self) -> None:
        # CREATE TABLE IF NOT EXISTS alone would leave the schema behind
        # schemata.toml, so the initializer also adds missing columns.
        async with self.pool.connection() as conn:
            await conn.execute(
                sql.SQL('ALTER TABLE {table} DROP COLUMN tags').format(
                    table=sql.Identifier(TEST_SCHEMA, 'tasks')
                )
            )
        await initializer.initialize()
        async with self.pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    'SELECT COUNT(*) FROM information_schema.columns'
                    ' WHERE table_schema = %s AND table_name = %s'
                    ' AND column_name = %s',
                    (TEST_SCHEMA, 'tasks', 'tags'),
                )
                row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(1, row[0])

    async def test_makes_api_paths_relative_to_the_task_org(self) -> None:
        # (organization, target organization, path) as stored before
        # 2.70.0, and the organization and path after the start.
        cases = {
            'moved': (
                'other',
                'acme',
                '/organizations/acme/projects',
                'acme',
                '/projects',
            ),
            'bare': ('acme', None, '/organizations/acme', 'acme', '/'),
            'kept': ('acme', None, '/tickets/', 'acme', '/tickets/'),
            'similar': (
                'acme',
                None,
                '/organizations/acme-corp/x',
                'acme',
                '/organizations/acme-corp/x',
            ),
            'system': (
                None,
                None,
                '/organizations/acme/projects',
                None,
                '/organizations/acme/projects',
            ),
        }
        async with self.pool.connection() as conn:
            for slug, (org, target_org, path, _, _) in cases.items():
                await self.tasks.create(
                    helpers.build_task(slug=slug, organization=org)
                )
                await conn.execute(
                    sql.SQL(
                        'UPDATE {table} SET target = target'
                        " || jsonb_build_object('path', %s::text)"
                        " || CASE WHEN %s::text IS NULL THEN '{{}}'::jsonb"
                        " ELSE jsonb_build_object('organization', %s::text)"
                        ' END WHERE slug = %s'
                    ).format(table=sql.Identifier(TEST_SCHEMA, 'tasks')),
                    (path, target_org, target_org, slug),
                )

        await initializer.initialize()

        for slug, (_, _, _, org, path) in cases.items():
            with self.subTest(slug=slug):
                task = await self.tasks.get(slug)
                assert task is not None
                assert isinstance(task.target, models.ApiTarget)
                self.assertEqual(
                    (org, path), (task.organization, task.target.path)
                )

    async def test_declared_columns_match_the_model(self) -> None:
        tables = {
            table['name']: table
            for table in initializer.load_schemata()['tables']
        }
        declared = set(tables['tasks']['columns'].keys())
        self.assertEqual(set(tasks_repo.COLUMNS), declared)
        self.assertEqual(set(models.Task.model_fields), declared)
        self.assertEqual(
            {
                'id',
                'task_id',
                'run_id',
                'acquired_at',
                'expires_at',
                'cancel_requested',
            },
            set(tables['run_leases']['columns'].keys()),
        )


class LifespanTests(StoreTestCase):
    async def test_a_failed_open_leaves_no_pool_behind(self) -> None:
        # Publishing the pool before it opened would make `pool()` hand out a
        # pool that never opened -- and is never closed -- instead of raising,
        # for every caller after a boot with Postgres unreachable.
        closed = False

        class Unopenable:
            async def open(self) -> None:
                raise psycopg.OperationalError('connection refused')

            async def close(self) -> None:
                nonlocal closed
                closed = True

        with unittest.mock.patch.object(
            store, 'create_pool', lambda: Unopenable()
        ):
            with self.assertRaises(psycopg.OperationalError):
                async with store.store_lifespan():
                    self.fail('the body must not run')
        self.assertTrue(closed)
        with self.assertRaises(RuntimeError):
            store.pool()


class CrudTests(StoreTestCase):
    async def test_create_and_get_round_trip(self) -> None:
        task = helpers.build_task(
            description='Recompute every project score',
            organization='aweber',
            tags=['scoring', 'nightly'],
            next_run_at=utc(2026, 7, 29, 6),
        )
        created = await self.tasks.create(task)
        self.assertEqual(task, created)
        fetched = await self.tasks.get(task.slug)
        self.assertEqual(task, fetched)

    async def test_round_trips_every_trigger_kind(self) -> None:
        for index, trigger in enumerate(
            (
                triggers.CronTrigger(expression='0 6 * * *', jitter=15),
                triggers.IntervalTrigger(minutes=30),
                triggers.CalendarTrigger(
                    months=1, at_time=datetime.time(9, 30)
                ),
                triggers.DateTrigger(run_at=utc(2027, 1, 1)),
            )
        ):
            with self.subTest(kind=trigger.kind):
                task = await self.tasks.create(
                    helpers.build_task(slug=f'task-{index}', trigger=trigger)
                )
                fetched = await self.tasks.get(task.slug)
                assert fetched is not None
                self.assertEqual(trigger, fetched.trigger)

    async def test_round_trips_a_gateway_target(self) -> None:
        task = helpers.build_task(
            slug='synthetic-delivery',
            identity=None,
            target=models.GatewayTarget(
                webhook_id='w-1',
                payload={'nested': {'values': [1, 2, 3]}},
                headers={'X-Source': 'scheduler'},
            ),
        )
        await self.tasks.create(task)
        fetched = await self.tasks.get(task.slug)
        assert fetched is not None
        self.assertEqual(task.target, fetched.target)
        self.assertIsNone(fetched.identity)

    async def test_get_unknown_slug(self) -> None:
        self.assertIsNone(await self.tasks.get('nope'))

    async def test_get_by_id(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        self.assertEqual(task, await self.tasks.get_by_id(task.id))

    async def test_get_by_unknown_id(self) -> None:
        self.assertIsNone(await self.tasks.get_by_id(uuid.uuid4()))

    async def test_a_foreign_service_account_is_refused_at_creation(
        self,
    ) -> None:
        # Fire time refuses it (ADR 0002), so storing it would only produce a
        # task that skips every firing.
        task = helpers.build_task(
            identity=models.Identity(
                kind='service_account', subject='someone-else'
            )
        )
        with self.assertRaises(tasks_repo.UnresolvableIdentity):
            await self.tasks.create(task)
        self.assertIsNone(await self.tasks.get(task.slug))

    async def test_a_delegated_task_is_still_creatable(self) -> None:
        # Refused at fire time until the token-exchange grant lands, but a
        # task may legitimately be written ahead of it.
        task = helpers.build_task(
            identity=models.Identity(
                kind='delegated_user',
                subject='scheduler-tests@example.com',
                consent_id='c-1',
            )
        )
        self.assertIsNotNone(await self.tasks.create(task))

    async def test_duplicate_slug_is_rejected(self) -> None:
        # `DuplicateSlug`, not `psycopg.errors.UniqueViolation`. Asserting the
        # raw driver error is what let it reach the endpoint unhandled as a
        # 500; the store now names its own constraint violation so a caller can
        # answer 409 without having to know psycopg.
        await self.tasks.create(helpers.build_task())
        with self.assertRaises(tasks_repo.DuplicateSlug):
            await self.tasks.create(helpers.build_task(id=uuid.uuid4()))

    async def test_slug_is_unique_per_organization(self) -> None:
        first = await self.tasks.create(
            helpers.build_task(organization='a', organization_id='org-a')
        )
        second = await self.tasks.create(
            helpers.build_task(organization='b', organization_id='org-b')
        )
        # Without the organization, the slug names more than one task.
        with self.assertRaises(tasks_repo.DuplicateSlug):
            await self.tasks.get(first.slug)
        self.assertEqual(first, await self.tasks.get(first.slug, 'a'))
        self.assertEqual(second, await self.tasks.get(second.slug, 'b'))
        self.assertEqual(
            first, await self.tasks.scoped(['org-a']).get(first.slug)
        )
        # With an organization, a task of no organization is the fallback.
        system = await self.tasks.create(helpers.build_task())
        self.assertEqual(first, await self.tasks.get(first.slug, 'a'))
        self.assertEqual(system, await self.tasks.get(first.slug, 'c'))
        # A move into an organization that has the slug is refused.
        with self.assertRaises(tasks_repo.DuplicateSlug):
            await self.tasks.update(
                second.model_copy(
                    update={'organization': 'a', 'organization_id': 'org-a'}
                ),
                before=second,
            )
        # A move into an organization without the slug succeeds. The
        # moved task then wins over the system task in that organization.
        moved = await self.tasks.update(
            second.model_copy(
                update={'organization': 'c', 'organization_id': 'org-c'}
            ),
            before=second,
        )
        assert moved is not None
        self.assertEqual('org-c', moved.organization_id)
        self.assertEqual(moved, await self.tasks.get(first.slug, 'c'))
        self.assertEqual(system, await self.tasks.get(first.slug, 'b'))
        # '' selects only the task of no organization.
        self.assertEqual(system, await self.tasks.get(first.slug, ''))
        # A scoped copy does not see the system task, and cannot change it.
        self.assertIsNone(await self.tasks.scoped(['org-b']).get(first.slug))
        self.assertIsNone(
            await self.tasks.scoped(['org-b']).set_enabled(
                system.id, enabled=False
            )
        )

    async def test_update_replaces_and_stamps(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        changed = task.model_copy(
            update={'name': 'Renamed', 'tags': ['changed']}
        )
        updated = await self.tasks.update(changed, before=task)
        assert updated is not None
        self.assertEqual('Renamed', updated.name)
        self.assertEqual(['changed'], updated.tags)
        self.assertGreater(updated.updated_at, task.updated_at)

    async def test_update_unknown_task(self) -> None:
        task = helpers.build_task()
        self.assertIsNone(
            await self.tasks.update(
                task.model_copy(update={'name': 'Renamed'}), before=task
            )
        )

    async def test_update_in_a_different_organization(self) -> None:
        for n, org_id in enumerate(ORGANIZATION_IDS):
            with self.subTest(organization_id=org_id):
                task = await self.tasks.create(
                    helpers.build_task(
                        slug=f'guarded-{n}', organization_id=org_id
                    )
                )
                changed = task.model_copy(update={'name': 'Renamed'})
                self.assertIsNone(
                    await self.tasks.update(
                        changed, before=task, organization_id='other-org'
                    )
                )
                updated = await self.tasks.update(
                    changed, before=task, organization_id=org_id
                )
                assert updated is not None
                self.assertEqual('Renamed', updated.name)

    async def test_delete_in_a_different_organization(self) -> None:
        for n, org_id in enumerate(ORGANIZATION_IDS):
            with self.subTest(organization_id=org_id):
                task = await self.tasks.create(
                    helpers.build_task(
                        slug=f'guarded-{n}', organization_id=org_id
                    )
                )
                self.assertFalse(
                    await self.tasks.delete(
                        task.slug, organization_id='other-org'
                    )
                )
                self.assertIsNotNone(await self.tasks.get(task.slug))
                self.assertTrue(
                    await self.tasks.delete(task.slug, organization_id=org_id)
                )

    async def test_delete_of_a_replaced_task(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        self.assertFalse(
            await self.tasks.delete(task.slug, task_id=uuid.uuid4())
        )
        self.assertIsNotNone(await self.tasks.get(task.slug))
        self.assertTrue(await self.tasks.delete(task.slug, task_id=task.id))

    async def test_delete(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        self.assertTrue(await self.tasks.delete(task.slug))
        self.assertFalse(await self.tasks.delete(task.slug))
        self.assertIsNone(await self.tasks.get(task.slug))

    async def test_delete_takes_the_tasks_leases_with_it(self) -> None:
        # There is no FK to cascade, and nothing else ever deletes a lease by
        # task_id, so without this a lease outlives its task forever.
        task = await self.tasks.create(helpers.build_task())
        await self.tasks.acquire_lease(
            task.id,
            run_id=uuid.uuid4(),
            limit=5,
            ttl=datetime.timedelta(minutes=5),
        )
        self.assertEqual(1, len(await self._lease_rows(task.id)))
        self.assertTrue(await self.tasks.delete(task.slug))
        self.assertEqual([], await self._lease_rows(task.id))

    async def test_delete_leaves_another_tasks_leases_alone(self) -> None:
        doomed = await self.tasks.create(helpers.build_task(slug='doomed'))
        keeper = await self.tasks.create(helpers.build_task(slug='keeper'))
        for task in (doomed, keeper):
            await self.tasks.acquire_lease(
                task.id,
                run_id=uuid.uuid4(),
                limit=5,
                ttl=datetime.timedelta(minutes=5),
            )
        await self.tasks.delete(doomed.slug)
        self.assertEqual([], await self._lease_rows(doomed.id))
        self.assertEqual(1, len(await self._lease_rows(keeper.id)))

    async def test_a_deleted_task_cannot_be_leased(self) -> None:
        # Deleting the rows atomically is not enough: a firing that acquires
        # its lease after the delete commits would insert a row for a task
        # that is gone, and `acquire_lease`'s expired-lease prune is scoped to
        # one task_id, so nothing would ever revisit it. `acquire_lease`
        # therefore re-checks existence under the same advisory lock that
        # `delete` takes, which is what orders the two.
        task = await self.tasks.create(helpers.build_task())
        await self.tasks.delete(task.slug)
        lease = await self.tasks.acquire_lease(
            task.id,
            run_id=uuid.uuid4(),
            limit=5,
            ttl=datetime.timedelta(minutes=5),
        )
        self.assertIsNone(lease)
        self.assertEqual([], await self._lease_rows(task.id))

    async def test_an_unknown_task_cannot_be_leased(self) -> None:
        lease = await self.tasks.acquire_lease(
            uuid.uuid4(),
            run_id=uuid.uuid4(),
            limit=5,
            ttl=datetime.timedelta(minutes=5),
        )
        self.assertIsNone(lease)

    async def test_set_enabled(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        paused = await self.tasks.set_enabled(task.id, enabled=False)
        assert paused is not None
        self.assertFalse(paused.enabled)
        resumed = await self.tasks.set_enabled(task.id, enabled=True)
        assert resumed is not None
        self.assertTrue(resumed.enabled)

    async def test_enabling_reschedules_from_now(self) -> None:
        task = await self.tasks.create(
            helpers.build_task(next_run_at=utc(2020, 1, 1))
        )
        await self.tasks.set_enabled(task.id, enabled=False)
        resumed = await self.tasks.set_enabled(task.id, enabled=True)
        assert resumed is not None
        assert resumed.next_run_at is not None
        self.assertGreater(
            resumed.next_run_at, datetime.datetime.now(datetime.UTC)
        )
        self.assertEqual(
            resumed.next_run_at,
            await self._column_value(task.id, 'next_run_at'),
        )

    async def test_disabling_leaves_the_schedule_alone(self) -> None:
        task = await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        paused = await self.tasks.set_enabled(task.id, enabled=False)
        assert paused is not None
        self.assertEqual(utc(2026, 7, 28, 6), paused.next_run_at)

    async def test_set_enabled_unknown_task(self) -> None:
        self.assertIsNone(
            await self.tasks.set_enabled(uuid.uuid4(), enabled=False)
        )

    async def test_set_enabled_in_a_different_organization(self) -> None:
        for n, org_id in enumerate(ORGANIZATION_IDS):
            with self.subTest(organization_id=org_id):
                task = await self.tasks.create(
                    helpers.build_task(
                        slug=f'guarded-{n}', organization_id=org_id
                    )
                )
                self.assertIsNone(
                    await self.tasks.set_enabled(
                        task.id, enabled=False, organization_id='other-org'
                    )
                )
                self.assertTrue(await self._column_value(task.id, 'enabled'))
                paused = await self.tasks.set_enabled(
                    task.id, enabled=False, organization_id=org_id
                )
                assert paused is not None
                self.assertFalse(paused.enabled)


class ListTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.tasks.create(
            helpers.build_task(
                slug='alpha', organization='aweber', tags=['scoring']
            )
        )
        await self.tasks.create(
            helpers.build_task(
                slug='beta',
                organization='other',
                kind='user',
                tags=['reports'],
            )
        )
        await self.tasks.create(
            helpers.build_task(slug='gamma', enabled=False)
        )

    async def test_lists_everything_ordered_by_slug(self) -> None:
        found = await self.tasks.search()
        self.assertEqual(
            ['alpha', 'beta', 'gamma'], [task.slug for task in found]
        )

    async def test_filters_by_organization(self) -> None:
        found = await self.tasks.search(organization='aweber')
        self.assertEqual(['alpha'], [task.slug for task in found])

    async def test_filters_by_kind(self) -> None:
        found = await self.tasks.search(kind='user')
        self.assertEqual(['beta'], [task.slug for task in found])

    async def test_filters_by_enabled(self) -> None:
        found = await self.tasks.search(enabled=False)
        self.assertEqual(['gamma'], [task.slug for task in found])

    async def test_filters_by_tag(self) -> None:
        found = await self.tasks.search(tag='reports')
        self.assertEqual(['beta'], [task.slug for task in found])

    async def test_filters_combine(self) -> None:
        found = await self.tasks.search(organization='aweber', kind='user')
        self.assertEqual([], found)


class ClaimTests(StoreTestCase):
    async def test_claims_a_due_task_and_advances_it(self) -> None:
        now = utc(2026, 7, 28, 6, 0, 30)
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        claimed = await self.tasks.claim_due(now)
        self.assertEqual(['nightly-recompute'], [t.slug for t in claimed])
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None
        self.assertEqual(now, stored.last_run_at)
        self.assertEqual(utc(2026, 7, 29, 6), stored.next_run_at)

    async def test_a_claim_holds_a_lease(self) -> None:
        # SCH-5: the drain count of a paused scheduler reads the leases.
        # A claim that has no lease yet still fires, so it must count.
        task = await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        (claimed,) = await self.tasks.claim_due(utc(2026, 7, 28, 6, 0, 30))
        self.assertEqual(
            [tasks_repo.claim_run_id(claimed)],
            await self._lease_rows(task.id),
        )

    async def test_does_not_reclaim_after_advancing(self) -> None:
        now = utc(2026, 7, 28, 6, 0, 30)
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        self.assertEqual(1, len(await self.tasks.claim_due(now)))
        self.assertEqual([], await self.tasks.claim_due(now))

    async def test_skips_future_tasks(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 29, 6))
        )
        self.assertEqual([], await self.tasks.claim_due(utc(2026, 7, 28, 6)))

    async def test_a_paused_scheduler_claims_nothing(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        # A pause of its own, so that the schedulers of other tests run on.
        self.tasks.pause_service = f'scheduler-{uuid.uuid4().hex[:8]}'
        async with self.pool.connection() as conn:
            await pauses.pause(conn, self.tasks.pause_service, 'ops', None)
        self.assertTrue(await self.tasks.paused())
        self.assertIsNone(await self.tasks.next_due_at())
        self.assertEqual([], await self.tasks.claim_due(utc(2026, 7, 28, 7)))
        async with self.pool.connection() as conn:
            await pauses.resume(conn, self.tasks.pause_service)
        self.assertFalse(await self.tasks.paused())
        self.assertEqual(
            1, len(await self.tasks.claim_due(utc(2026, 7, 28, 7)))
        )

    async def test_skips_disabled_tasks(self) -> None:
        await self.tasks.create(
            helpers.build_task(enabled=False, next_run_at=utc(2026, 7, 28, 6))
        )
        self.assertEqual([], await self.tasks.claim_due(utc(2026, 7, 28, 7)))

    async def test_skips_unscheduled_tasks(self) -> None:
        await self.tasks.create(helpers.build_task(next_run_at=None))
        self.assertEqual([], await self.tasks.claim_due(utc(2026, 7, 28, 7)))

    async def test_one_shot_stops_after_firing(self) -> None:
        await self.tasks.create(
            helpers.build_task(
                trigger=triggers.DateTrigger(run_at=utc(2026, 7, 28, 6)),
                next_run_at=utc(2026, 7, 28, 6),
            )
        )
        self.assertEqual(
            1, len(await self.tasks.claim_due(utc(2026, 7, 28, 6)))
        )
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None
        self.assertIsNone(stored.next_run_at)

    async def test_honors_the_limit(self) -> None:
        for index in range(5):
            await self.tasks.create(
                helpers.build_task(
                    slug=f'task-{index}', next_run_at=utc(2026, 7, 28, 6)
                )
            )
        claimed = await self.tasks.claim_due(utc(2026, 7, 28, 7), limit=2)
        self.assertEqual(2, len(claimed))

    async def test_a_held_claim_is_skipped_not_blocked(self) -> None:
        """The single-firing guarantee, demonstrated directly.

        A second claimer running while the first transaction is still open
        returns nothing rather than waiting — that is `SKIP LOCKED` doing the
        arbitration a distributed lock would otherwise have to do.
        """
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        now = utc(2026, 7, 28, 7)
        async with self.pool.connection() as holder:
            async with holder.transaction():
                async with holder.cursor() as cursor:
                    await cursor.execute(
                        sql.SQL(
                            'SELECT id FROM {table} WHERE enabled'
                            ' AND next_run_at <= %s FOR UPDATE SKIP LOCKED'
                        ).format(table=sql.Identifier(TEST_SCHEMA, 'tasks')),
                        (now,),
                    )
                    self.assertEqual(1, len(await cursor.fetchall()))
                # The row is locked and uncommitted here.
                second = await asyncio.wait_for(
                    self.tasks.claim_due(now), timeout=5
                )
                self.assertEqual([], second)

    async def test_concurrent_claimers_never_double_fire(self) -> None:
        for index in range(10):
            await self.tasks.create(
                helpers.build_task(
                    slug=f'task-{index}', next_run_at=utc(2026, 7, 28, 6)
                )
            )
        now = utc(2026, 7, 28, 7)
        # A comprehension, not `[...] * 4`: list multiplication repeats one
        # reference, which models a single claimer making four calls rather
        # than the four replicas this test is about.
        claimers = [
            tasks_repo.Tasks(self.pool, schema=TEST_SCHEMA) for _ in range(4)
        ]
        results = await asyncio.gather(
            *(claimer.claim_due(now) for claimer in claimers)
        )
        claimed = [task.slug for batch in results for task in batch]
        self.assertEqual(10, len(claimed))
        self.assertEqual(10, len(set(claimed)))


class OutcomeTests(StoreTestCase):
    async def test_skip_increments_and_other_outcomes_reset(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        await self.tasks.record_outcome(task.id, skipped=True)
        await self.tasks.record_outcome(task.id, skipped=True)
        self.assertEqual(
            2, await self._column_value(task.id, 'consecutive_skips')
        )
        await self.tasks.record_outcome(task.id)
        self.assertEqual(
            0, await self._column_value(task.id, 'consecutive_skips')
        )

    async def test_no_effect_counter_is_independent(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        await self.tasks.record_outcome(task.id, no_effect=True)
        self.assertEqual(
            1, await self._column_value(task.id, 'consecutive_no_effect')
        )
        self.assertEqual(
            0, await self._column_value(task.id, 'consecutive_skips')
        )


class LeasedTaskTestCase(StoreTestCase):
    """One stored task plus the lease fixture its subclasses share."""

    ONE_MINUTE = datetime.timedelta(minutes=1)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.task = await self.tasks.create(helpers.build_task())

    async def _acquire(
        self,
        *,
        limit: int = 1,
        ttl: datetime.timedelta | None = None,
        repo: tasks_repo.Tasks | None = None,
        run_id: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        return await (repo or self.tasks).acquire_lease(
            self.task.id,
            run_id=run_id or uuid.uuid4(),
            limit=limit,
            ttl=ttl or self.ONE_MINUTE,
        )


class LeaseTests(LeasedTaskTestCase):
    """`max_running_instances` has to hold across replicas, not per process."""

    async def test_a_free_slot_is_granted_and_released(self) -> None:
        run_id = uuid.uuid4()
        self.assertIsNotNone(await self._acquire(run_id=run_id))
        self.assertIsNone(await self._acquire())
        await self.tasks.release_lease(run_id)
        self.assertIsNotNone(await self._acquire())

    async def test_the_limit_is_per_task_not_global(self) -> None:
        other = await self.tasks.create(helpers.build_task(slug='other'))
        self.assertIsNotNone(await self._acquire())
        self.assertIsNotNone(
            await self.tasks.acquire_lease(
                other.id,
                run_id=uuid.uuid4(),
                limit=1,
                ttl=self.ONE_MINUTE,
            )
        )

    async def test_a_higher_limit_grants_more_slots(self) -> None:
        self.assertIsNotNone(await self._acquire(limit=2))
        self.assertIsNotNone(await self._acquire(limit=2))
        self.assertIsNone(await self._acquire(limit=2))

    async def test_a_separate_repository_sees_the_same_slots(self) -> None:
        # Stands in for a second replica: an in-memory counter would grant
        # both, which is the defect this table exists to close.
        other_replica = tasks_repo.Tasks(self.pool, schema=TEST_SCHEMA)
        self.assertIsNotNone(await self._acquire())
        self.assertIsNone(await self._acquire(repo=other_replica))

    async def test_concurrent_acquirers_do_not_oversubscribe(self) -> None:
        replicas = [
            tasks_repo.Tasks(self.pool, schema=TEST_SCHEMA) for _ in range(6)
        ]
        granted = await asyncio.gather(
            *(self._acquire(limit=2, repo=replica) for replica in replicas)
        )
        self.assertEqual(2, len([lease for lease in granted if lease]))

    async def test_an_expired_lease_frees_its_slot(self) -> None:
        # A replica killed mid-run never releases; without expiry the task
        # would never fire again.
        self.assertIsNotNone(
            await self._acquire(ttl=datetime.timedelta(seconds=-1))
        )
        self.assertIsNotNone(await self._acquire())

    async def test_releasing_an_unknown_lease_is_harmless(self) -> None:
        await self.tasks.release_lease(uuid.uuid4())

    async def test_a_renewal_reports_a_live_lease(self) -> None:
        run_id = uuid.uuid4()
        await self._acquire(run_id=run_id)
        self.assertTrue(await self.tasks.renew_lease(run_id, self.ONE_MINUTE))

    async def test_a_renewal_reports_an_expired_lease(self) -> None:
        # Another firing can take the slot of an expired lease, so the
        # renewal must not bring it back.
        run_id = uuid.uuid4()
        await self._acquire(run_id=run_id, ttl=datetime.timedelta(seconds=-1))
        self.assertFalse(await self.tasks.renew_lease(run_id, self.ONE_MINUTE))


class CancelRequestTests(LeasedTaskTestCase):
    """The lease row is what makes a run cancellable by id."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.run_id = uuid.uuid4()

    async def _lease(self, run_id: uuid.UUID | None = None) -> uuid.UUID:
        lease = await self._acquire(run_id=run_id or self.run_id)
        assert lease is not None
        return lease

    async def test_requesting_a_cancel_marks_the_lease(self) -> None:
        await self._lease()
        self.assertFalse(await self.tasks.cancel_requested(self.run_id))
        self.assertTrue(await self.tasks.request_cancel(str(self.run_id)))
        self.assertTrue(await self.tasks.cancel_requested(self.run_id))

    async def test_a_run_with_no_lease_cannot_be_cancelled(self) -> None:
        # Finished, never started, or its replica died and the lease expired.
        # All three look alike, and all three mean there is nothing to stop.
        self.assertFalse(await self.tasks.request_cancel(str(uuid.uuid4())))

    async def test_a_released_lease_cannot_be_cancelled(self) -> None:
        await self._lease()
        await self.tasks.release_lease(self.run_id)
        self.assertFalse(await self.tasks.request_cancel(str(self.run_id)))

    async def test_cancel_requested_is_false_for_an_unknown_run(self) -> None:
        self.assertFalse(await self.tasks.cancel_requested(uuid.uuid4()))

    async def test_a_cancel_reaches_a_listener(self) -> None:
        """The NOTIFY is the enforcement half; without it the flag is inert."""
        await self._lease()
        async with self.pool.connection() as listener:
            await listener.set_autocommit(True)
            await listener.execute(
                sql.SQL('LISTEN {channel}').format(
                    channel=sql.Identifier(tasks_repo.CANCEL_CHANNEL)
                )
            )
            await self.tasks.request_cancel(str(self.run_id))
            notices = listener.notifies(timeout=5, stop_after=1)
            payloads = [notice.payload async for notice in notices]
        self.assertEqual([str(self.run_id)], payloads)

    async def test_the_lease_records_which_run_holds_it(self) -> None:
        await self._lease()
        self.assertEqual([self.run_id], await self._lease_rows(self.task.id))


class ScheduleTests(StoreTestCase):
    async def test_reschedule_computes_from_now(self) -> None:
        task = await self.tasks.create(
            helpers.build_task(
                trigger=triggers.IntervalTrigger(hours=1), next_run_at=None
            )
        )
        following = await self.tasks.reschedule(task)
        assert following is not None
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertEqual(following, stored.next_run_at)

    async def test_next_due_at_returns_the_soonest(self) -> None:
        await self.tasks.create(
            helpers.build_task(slug='later', next_run_at=utc(2026, 7, 30, 6))
        )
        await self.tasks.create(
            helpers.build_task(slug='sooner', next_run_at=utc(2026, 7, 29, 6))
        )
        self.assertEqual(utc(2026, 7, 29, 6), await self.tasks.next_due_at())

    async def test_next_due_at_with_no_tasks(self) -> None:
        self.assertIsNone(await self.tasks.next_due_at())


class UpdateInvariantTests(StoreTestCase):
    """`update` guards the same invariant `create` does."""

    async def test_update_refuses_an_unresolvable_identity(self) -> None:
        # The store, not just `patch_task`. A full-replace update is a path
        # into the table, and the invariant is that no path can leave a task
        # in a state fire time would refuse.
        task = await self.tasks.create(helpers.build_task())
        broken = task.model_copy(
            update={
                'identity': models.Identity(
                    kind='service_account', subject='not-the-scheduler'
                )
            }
        )
        with self.assertRaises(tasks_repo.UnresolvableIdentity):
            await self.tasks.update(broken, before=task)
        # And the stored row is untouched.
        stored = await self.tasks.get(task.slug)
        assert stored is not None and stored.identity is not None
        self.assertEqual('imbi-scheduler', stored.identity.subject)

    async def test_update_still_accepts_a_resolvable_identity(self) -> None:
        task = await self.tasks.create(helpers.build_task())
        renamed = task.model_copy(update={'name': 'Renamed'})
        updated = await self.tasks.update(renamed, before=task)
        assert updated is not None
        self.assertEqual('Renamed', updated.name)

    async def test_update_from_a_stale_read_keeps_the_claim(self) -> None:
        # SCH-1: a patch reads the task, the engine claims it, then the
        # patch writes. The write must not put back the old next_run_at,
        # else the same occurrence fires again.
        due = utc(2026, 7, 28, 6)
        task = await self.tasks.create(helpers.build_task(next_run_at=due))
        self.assertEqual(1, len(await self.tasks.claim_due(due)))
        claimed = await self.tasks.get(task.slug)
        assert claimed is not None
        await self.tasks.update(
            task.model_copy(update={'name': 'Renamed'}), before=task
        )
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertEqual('Renamed', stored.name)
        self.assertEqual(claimed.next_run_at, stored.next_run_at)
        self.assertEqual(claimed.last_run_at, stored.last_run_at)
        self.assertEqual([], await self.tasks.claim_due(due))

    async def test_update_from_a_stale_read_keeps_a_pause(self) -> None:
        # SCH-1: a pause between the read and the write of a patch stays.
        task = await self.tasks.create(helpers.build_task())
        await self.tasks.set_enabled(task.id, enabled=False)
        await self.tasks.update(
            task.model_copy(update={'name': 'Renamed'}), before=task
        )
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertFalse(stored.enabled)

    async def test_update_writes_only_what_changed(self) -> None:
        # SCH-1: the columns that the caller did not change keep the
        # values that other writers gave them, whatever the column.
        task = await self.tasks.create(helpers.build_task())
        others = {
            'enabled': False,
            'next_run_at': utc(2030, 1, 1),
            'last_run_at': utc(2026, 7, 28, 6),
            'consecutive_skips': 2,
            'consecutive_no_effect': 3,
        }
        async with self.pool.connection() as conn:
            await conn.execute(
                sql.SQL('UPDATE {} SET {} WHERE id = %s').format(
                    sql.Identifier(TEST_SCHEMA, 'tasks'),
                    sql.SQL(', ').join(
                        sql.SQL('{} = %s').format(sql.Identifier(col))
                        for col in others
                    ),
                ),
                (*others.values(), task.id),
            )
        await self.tasks.update(
            task.model_copy(update={'name': 'Renamed'}), before=task
        )
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertEqual('Renamed', stored.name)
        for col, value in others.items():
            self.assertEqual(value, getattr(stored, col), col)
        # A column that the caller changed is written.
        later = utc(2031, 1, 1)
        await self.tasks.update(
            stored.model_copy(update={'next_run_at': later}), before=stored
        )
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertEqual(later, stored.next_run_at)

    async def test_no_task_is_written_to_a_deleted_organization(
        self,
    ) -> None:
        # SCH-3: an organization delete counts the tasks of the
        # organization, so a create or a move after it must fail.
        deleted = f'org-deleted-{uuid.uuid4().hex}'
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO organizations.deleted (organization_id)'
                ' VALUES (%s)',
                (deleted,),
            )
        with self.assertRaises(relational.OrganizationDeleted):
            await self.tasks.create(
                helpers.build_task(
                    organization='gone', organization_id=deleted
                )
            )
        task = await self.tasks.create(helpers.build_task())
        with self.assertRaises(relational.OrganizationDeleted):
            await self.tasks.update(
                task.model_copy(
                    update={'organization': 'gone', 'organization_id': deleted}
                ),
                before=task,
            )
        stored = await self.tasks.get_by_id(task.id)
        assert stored is not None
        self.assertEqual(task.organization_id, stored.organization_id)

    async def test_update_from_a_stale_read_keeps_a_resume_firing(
        self,
    ) -> None:
        # A patch reads a paused task, a resume commits, then the patch
        # changes the trigger. The firing time follows from the stored
        # enabled, so the resumed task still fires.
        task = await self.tasks.create(helpers.build_task())
        paused = await self.tasks.set_enabled(task.id, enabled=False)
        assert paused is not None
        await self.tasks.set_enabled(task.id, enabled=True)
        changed = paused.model_copy(
            update={
                'trigger': triggers.CronTrigger(expression='0 7 * * *'),
                'next_run_at': None,
            }
        )
        await self.tasks.update(changed, before=paused)
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertTrue(stored.enabled)
        self.assertEqual(
            changed.next_fire_time(datetime.datetime.now(datetime.UTC)),
            stored.next_run_at,
        )


class SystemTaskSeedTests(StoreTestCase):
    """`system_tasks.seed` creates what is missing and changes nothing else."""

    DEFINITIONS: typing.ClassVar[tuple[dict[str, typing.Any], ...]] = (
        {
            'slug': 'nightly-recompute',
            'name': 'Nightly recompute',
            'trigger': triggers.CronTrigger(expression='0 6 * * *'),
            'target': models.ApiTarget(
                method='POST', path='/maintenance/operations/rescore/run'
            ),
        },
    )

    async def test_creates_a_missing_task(self) -> None:
        created = await system_tasks.seed(self.tasks, self.DEFINITIONS)
        self.assertEqual(['nightly-recompute'], created)
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None and stored.identity is not None
        self.assertEqual('system', stored.kind)
        self.assertEqual('imbi-scheduler', stored.identity.subject)
        self.assertEqual('imbi-scheduler', stored.created_by)
        self.assertIsNotNone(stored.next_run_at)

    async def test_keeps_an_operator_change(self) -> None:
        await system_tasks.seed(self.tasks, self.DEFINITIONS)
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None
        await self.tasks.update(
            stored.model_copy(
                update={
                    'trigger': triggers.CronTrigger(expression='0 7 * * *')
                }
            ),
            before=stored,
        )
        created = await system_tasks.seed(self.tasks, self.DEFINITIONS)
        self.assertEqual([], created)
        kept = await self.tasks.get('nightly-recompute')
        assert kept is not None
        self.assertEqual(
            triggers.CronTrigger(expression='0 7 * * *'), kept.trigger
        )

    async def test_every_shipped_definition_is_valid(self) -> None:
        # A bad entry would otherwise fail only at scheduler startup.
        created = await system_tasks.seed(self.tasks)
        self.assertEqual(
            [d['slug'] for d in system_tasks.SYSTEM_TASKS], created
        )
