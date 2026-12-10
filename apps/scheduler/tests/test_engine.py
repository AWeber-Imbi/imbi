"""Engine tests.

The executor is replaced with a stub so these exercise scheduling decisions —
claiming, misfire, instance limits, counter streaks — rather than HTTP.
"""

import asyncio
import contextlib
import datetime
import typing
import unittest.mock
import uuid

from apps.scheduler.tests import helpers, test_store
from imbi.common import clickhouse
from imbi.scheduler import (
    engine,
    lifespans,
    models,
    runs,
    settings,
    store,
)
from imbi.scheduler import (
    executor as executor_module,
)
from imbi.scheduler.store import tasks as tasks_repo


def utc(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=datetime.UTC)


class StubExecutor:
    """Records what it was asked to fire and returns a canned outcome."""

    def __init__(
        self,
        state: models.RunState = 'succeeded',
        *,
        delay: float = 0.0,
        raises: bool = False,
        delays: dict[str, float] | None = None,
    ) -> None:
        self.state = state
        self.delay = delay
        self.raises = raises
        #: Per-slug override of `delay`, for tests that need one firing in a
        #: tick to still be running while another has already finished.
        self.delays = delays or {}
        self.fired: list[str] = []
        #: The accountable person of each task fired, in order.
        self.accountable: list[str] = []
        #: Set on entry to `execute`. When `release` is set to an event, each
        #: call holds until that event is set, so a test controls how long a
        #: run stays in flight instead of guessing with a delay.
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def execute(
        self,
        task: models.Task,
        fired_at: datetime.datetime,
        *,
        run_id: uuid.UUID | None = None,
        trace_id: str = '',
        accountable: str | None = None,
    ) -> runs.Run:
        self.fired.append(task.slug)
        self.accountable.append(accountable or task.accountable)
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        delay = self.delays.get(task.slug, self.delay)
        if delay:
            await asyncio.sleep(delay)
        if self.raises:
            raise RuntimeError('boom')
        run = runs.start(task, fired_at, run_id=run_id, trace_id=trace_id)
        # Finish at `fired_at` rather than the wall clock: the engine tests
        # tick at fixed dates, and a real-clock finish drifts past the
        # UInt32 `duration_ms` column once those dates are 49.7 days old.
        return runs.finish(
            run,
            self.state,
            runs.Outcome(http_status=202),
            finished_at=fired_at,
        )

    async def dry_run(
        self, task: models.Task, fired_at: datetime.datetime
    ) -> executor_module.DryRun:
        del fired_at
        self.dry_ran = getattr(self, 'dry_ran', [])
        self.dry_ran.append(task.slug)
        return executor_module.DryRun(
            would_run=True, method='POST', url='https://api.test/x'
        )


class EngineTestCase(test_store.StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.assertTrue(await clickhouse.initialize())
        await clickhouse.setup_schema()
        self.executor = StubExecutor()
        self.settings = settings.Scheduler(
            consecutive_skips_limit=3, consecutive_no_effect_limit=3
        )
        self.engine = engine.Engine(
            self.tasks,
            self.executor,  # type: ignore[arg-type]
            self.settings,
        )

    async def asyncTearDown(self) -> None:
        await clickhouse.aclose()
        await super().asyncTearDown()


class TickTests(EngineTestCase):
    async def test_fires_a_due_task(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        fired = await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        self.assertEqual(['nightly-recompute'], self.executor.fired)
        self.assertEqual(['succeeded'], [run.state for run in fired])

    async def test_nothing_due(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 30, 6))
        )
        self.assertEqual([], await self.engine.tick(utc(2026, 7, 28, 6)))
        self.assertEqual([], self.executor.fired)

    async def test_fires_several_tasks_concurrently(self) -> None:
        for index in range(4):
            await self.tasks.create(
                helpers.build_task(
                    slug=f'task-{index}', next_run_at=utc(2026, 7, 28, 6)
                )
            )
        fired = await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        self.assertEqual(4, len(fired))
        self.assertEqual(4, len(set(self.executor.fired)))

    async def test_records_the_run(self) -> None:
        now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        task = await self.tasks.create(helpers.build_task(next_run_at=now))
        await self.engine.tick(now + datetime.timedelta(seconds=5))
        history = await runs.for_task(task.id)
        self.assertEqual(1, len(history))
        self.assertEqual('succeeded', history[0].state)

    async def test_a_lease_release_failure_still_records(self) -> None:
        # SCH-2: a failed release must not skip the terminal record, else
        # the run stays `running` in the history.
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        record = unittest.mock.AsyncMock()
        with (
            unittest.mock.patch.object(
                self.tasks,
                'release_lease',
                unittest.mock.AsyncMock(side_effect=RuntimeError('db blip')),
            ),
            unittest.mock.patch.object(runs, 'record', record),
        ):
            fired = await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        self.assertEqual(['succeeded'], [run.state for run in fired])
        self.assertEqual(
            ['succeeded'],
            [call.args[0].state for call in record.await_args_list],
        )

    async def test_a_recording_failure_does_not_cancel_siblings(self) -> None:
        # `_execute` catches its own failures, but `_record` — the ClickHouse
        # write — does not. Propagating that out of the tick's `gather` would
        # cancel every sibling firing, including ones whose request is already
        # on the wire, so the effect would land with no run row for it.
        for index in range(4):
            await self.tasks.create(
                helpers.build_task(
                    slug=f'task-{index}', next_run_at=utc(2026, 7, 28, 6)
                )
            )
        self.executor.delays = {f'task-{index}': 0.25 for index in range(1, 4)}
        original = self.engine._record

        async def record(task: models.Task, run: runs.Run) -> runs.Run:
            if task.slug == 'task-0':
                raise RuntimeError('clickhouse is down')
            return await original(task, run)

        with unittest.mock.patch.object(self.engine, '_record', record):
            fired = await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        self.assertEqual(
            {'task-1', 'task-2', 'task-3'}, {run.task_slug for run in fired}
        )
        # And every sibling ran to completion rather than being cancelled
        # part-way through its outbound call.
        self.assertEqual(
            {'task-0', 'task-1', 'task-2', 'task-3'}, set(self.executor.fired)
        )
        self.assertEqual({'succeeded'}, {run.state for run in fired})

    async def test_a_history_write_failure_does_not_break_run_now(
        self,
    ) -> None:
        # The firing has already hit the real target by the time `_record`
        # runs, so a ClickHouse outage must not turn a delivered action into
        # a 500 from `POST /tasks/{slug}/run`.
        self.executor.state = 'skipped'
        task = await self.tasks.create(helpers.build_task())

        async def boom(_run: runs.Run) -> None:
            raise RuntimeError('clickhouse is down')

        with unittest.mock.patch.object(runs, 'record', boom):
            run = await self.engine.run_now(task)
        self.assertEqual('skipped', run.state)
        self.assertEqual(['nightly-recompute'], self.executor.fired)
        # The Postgres leg of the gather still landed: the skip was counted
        # even though the ClickHouse leg raised.
        self.assertEqual(
            1, await self._column_value(task.id, 'consecutive_skips')
        )

    async def test_an_outcome_write_failure_does_not_break_run_now(
        self,
    ) -> None:
        task = await self.tasks.create(helpers.build_task())

        async def boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError('postgres is down')

        with unittest.mock.patch.object(self.tasks, 'record_outcome', boom):
            run = await self.engine.run_now(task)
        self.assertEqual('succeeded', run.state)
        # And the run still reached history, since the legs are independent.
        self.assertEqual(
            ['succeeded'], [r.state for r in await runs.for_task(task.id)]
        )

    async def test_a_decline_survives_a_history_write_failure(self) -> None:
        # `run_now` reaches `_decline` through `_fire_under_lease` with
        # nothing in between, so an unguarded write here answers 500 for what
        # is a successful -- if negative -- outcome. `tick` would absorb it;
        # the endpoint would not.
        task = await self.tasks.create(
            helpers.build_task(
                execution=models.ExecutionPolicy(max_running_instances=1)
            )
        )
        # Hold the only slot so the next firing is declined.
        await self.tasks.acquire_lease(
            task.id,
            run_id=uuid.uuid4(),
            limit=1,
            ttl=datetime.timedelta(minutes=5),
        )

        async def boom(_run: runs.Run) -> None:
            raise RuntimeError('clickhouse is down')

        with unittest.mock.patch.object(runs, 'record', boom):
            run = await self.engine.run_now(task)
        self.assertEqual('skipped', run.state)
        self.assertIn('max_running_instances', run.error_message)
        self.assertEqual([], self.executor.fired)

    async def test_an_executor_crash_is_recorded_as_failure(self) -> None:
        self.executor.raises = True
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        fired = await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        self.assertEqual(['failed'], [run.state for run in fired])
        self.assertEqual('internal', fired[0].error_type)


class MisfireTests(EngineTestCase):
    async def test_late_firing_within_grace_still_runs(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        fired = await self.engine.tick(utc(2026, 7, 28, 6, 4))
        self.assertEqual(['succeeded'], [run.state for run in fired])

    async def test_beyond_grace_is_skipped(self) -> None:
        task = await self.tasks.create(
            helpers.build_task(next_run_at=utc(2026, 7, 28, 6))
        )
        fired = await self.engine.tick(utc(2026, 7, 28, 7))
        self.assertEqual(['skipped'], [run.state for run in fired])
        self.assertIn('misfired', fired[0].error_message)
        # The history row carries the run ID of the claimed occurrence.
        self.assertEqual(str(tasks_repo.claim_run_id(task)), fired[0].run_id)
        self.assertEqual([], self.executor.fired)
        # The lease of the claim goes with the misfire.
        self.assertEqual([], await self._lease_rows(task.id))

    async def test_disabled_grace_never_misfires(self) -> None:
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        fired = await self.engine.tick(utc(2026, 7, 29, 6))
        self.assertEqual(['succeeded'], [run.state for run in fired])

    async def test_a_long_gap_fires_once_not_once_per_interval(self) -> None:
        # Coalescing falls out of claiming: one claim per due timestamp.
        await self.tasks.create(
            helpers.build_task(
                trigger={'kind': 'interval', 'minutes': 1},
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        await self.engine.tick(utc(2026, 7, 28, 8))
        self.assertEqual(1, len(self.executor.fired))


class InstanceLimitTests(EngineTestCase):
    async def test_the_lease_outlives_its_ttl_while_running(self) -> None:
        # SCH-4: a run that takes longer than the lease TTL (many retries,
        # a long wait for a slot) keeps its slot, so a second firing does
        # not start while it runs.
        release = self.executor.release = asyncio.Event()
        task = await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(
                    max_running_instances=1, misfire_grace_time=None
                ),
            )
        )
        ttl = datetime.timedelta(seconds=1.5)
        with unittest.mock.patch.object(engine, 'LEASE_TTL', ttl):
            first = asyncio.create_task(self.engine.tick(utc(2026, 7, 28, 6)))
            await asyncio.wait_for(self.executor.started.wait(), timeout=10)
            await asyncio.sleep(3 * ttl.total_seconds())
            lease = await self.tasks.acquire_lease(
                task.id, run_id=uuid.uuid4(), limit=1, ttl=ttl
            )
            release.set()
            await first
        self.assertIsNone(lease)

    async def test_a_run_that_cannot_renew_its_lease_is_stopped(
        self,
    ) -> None:
        # A second firing can take the slot once the lease expires, so
        # the run stops instead of overlapping it.
        # The executor holds until cancelled: only the stop ends the tick.
        self.executor.release = asyncio.Event()
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(
                    max_running_instances=1, misfire_grace_time=None
                ),
            )
        )
        # A controlled clock: each failed attempt moves it 0.25s, so the
        # retry count does not depend on how late the loop wakes. With a
        # TTL of 0.6s, the first failure leaves time for one more attempt,
        # and the second does not.
        clock = unittest.mock.Mock()
        clock.monotonic.return_value = 0.0

        async def fail(*_args: object) -> bool:
            clock.monotonic.return_value += 0.25
            raise RuntimeError('down')

        renew = unittest.mock.AsyncMock(side_effect=fail)
        ttl = datetime.timedelta(seconds=0.6)
        with (
            unittest.mock.patch.object(engine, 'LEASE_TTL', ttl),
            unittest.mock.patch.object(engine, 'time', clock),
            unittest.mock.patch.object(self.tasks, 'renew_lease', renew),
        ):
            fired = await asyncio.wait_for(
                self.engine.tick(utc(2026, 7, 28, 6)), timeout=10
            )
        self.assertEqual(['failed'], [run.state for run in fired])
        self.assertEqual('lease_lost', fired[0].error_type)
        self.assertEqual(2, renew.await_count)

    async def test_a_lease_lost_during_the_cancel_read_stops_the_run(
        self,
    ) -> None:
        # The lease is lost while the second cancel read is pending, before
        # any executor exists, so nothing else can stop the run.
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        reads = 0

        async def lose_on_second_read(run_id: uuid.UUID) -> bool:
            nonlocal reads
            reads += 1
            if reads == 2:
                self.engine._lose(str(run_id))
            return False

        with unittest.mock.patch.object(
            self.tasks, 'cancel_requested', lose_on_second_read
        ):
            fired = await self.engine.tick(utc(2026, 7, 28, 6))
        self.assertEqual('lease_lost', fired[0].error_type)
        self.assertIn('before the request was sent', fired[0].error_message)
        self.assertEqual([], self.executor.fired)

    async def test_a_stalled_renewal_stops_the_run_at_expiry(self) -> None:
        # A renewal that never returns is cut off when the lease expires,
        # so the run cannot outlive its lease while the call hangs.
        self.executor.release = asyncio.Event()
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )

        async def stall(*_args: object) -> bool:
            await asyncio.Event().wait()
            return True

        renew = unittest.mock.AsyncMock(side_effect=stall)
        ttl = datetime.timedelta(seconds=0.6)
        with (
            unittest.mock.patch.object(engine, 'LEASE_TTL', ttl),
            unittest.mock.patch.object(self.tasks, 'renew_lease', renew),
        ):
            fired = await asyncio.wait_for(
                self.engine.tick(utc(2026, 7, 28, 6)), timeout=10
            )
        self.assertEqual('lease_lost', fired[0].error_type)
        self.assertEqual(1, renew.await_count)

    async def test_a_run_whose_lease_is_gone_is_stopped(self) -> None:
        self.executor.release = asyncio.Event()
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        renew = unittest.mock.AsyncMock(return_value=False)
        ttl = datetime.timedelta(seconds=0.6)
        with (
            unittest.mock.patch.object(engine, 'LEASE_TTL', ttl),
            unittest.mock.patch.object(self.tasks, 'renew_lease', renew),
        ):
            fired = await asyncio.wait_for(
                self.engine.tick(utc(2026, 7, 28, 6)), timeout=10
            )
        self.assertEqual('lease_lost', fired[0].error_type)
        self.assertEqual(1, renew.await_count)

    def _slow_acquire(
        self, clock: unittest.mock.Mock, seconds: float
    ) -> unittest.mock.AsyncMock:
        """Return an acquire_lease that moves `clock` by `seconds`."""
        acquire = self.tasks.acquire_lease

        async def slow(*args: object, **kwargs: typing.Any) -> object:
            clock.monotonic.return_value += seconds
            return await acquire(*args, **kwargs)

        return unittest.mock.AsyncMock(side_effect=slow)

    async def test_a_lease_that_expires_during_acquire_does_not_run(
        self,
    ) -> None:
        # The wait for the lock used the whole TTL: a second firing can
        # already hold the slot, so the run must not start.
        task = await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        clock = unittest.mock.Mock()
        clock.monotonic.return_value = 0.0
        with (
            unittest.mock.patch.object(engine, 'time', clock),
            unittest.mock.patch.object(
                self.tasks,
                'acquire_lease',
                self._slow_acquire(clock, engine.LEASE_TTL.total_seconds()),
            ),
        ):
            fired = await self.engine.tick(utc(2026, 7, 28, 6))
        self.assertEqual(['failed'], [run.state for run in fired])
        self.assertEqual('lease_lost', fired[0].error_type)
        self.assertEqual([], self.executor.fired)
        self.assertEqual([], await self._lease_rows(task.id))

    async def test_a_late_acquire_renews_at_once(self) -> None:
        # Most of the TTL went to the acquire, so the first renewal does
        # not wait a full interval.
        release = self.executor.release = asyncio.Event()
        await self.tasks.create(
            helpers.build_task(
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(misfire_grace_time=None),
            )
        )
        clock = unittest.mock.Mock()
        clock.monotonic.return_value = 0.0
        renewed = asyncio.Event()

        async def renew(*_args: object) -> bool:
            renewed.set()
            return True

        with (
            unittest.mock.patch.object(engine, 'time', clock),
            unittest.mock.patch.object(
                self.tasks,
                'acquire_lease',
                self._slow_acquire(
                    clock, engine.LEASE_TTL.total_seconds() * 0.8
                ),
            ),
            unittest.mock.patch.object(
                self.tasks,
                'renew_lease',
                unittest.mock.AsyncMock(side_effect=renew),
            ),
        ):
            first = asyncio.create_task(self.engine.tick(utc(2026, 7, 28, 6)))
            await asyncio.wait_for(renewed.wait(), timeout=5)
            release.set()
            fired = await first
        self.assertEqual(['succeeded'], [run.state for run in fired])

    async def test_the_limit_holds_across_replicas(self) -> None:
        # The reason the limit is a lease in Postgres rather than a counter in
        # the process: a second replica claims the next firing while the first
        # is still executing the previous one.
        release = self.executor.release = asyncio.Event()
        task = await self.tasks.create(
            helpers.build_task(
                trigger={'kind': 'interval', 'seconds': 1},
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(
                    max_running_instances=1, misfire_grace_time=None
                ),
            )
        )
        other = engine.Engine(
            tasks_repo.Tasks(self.pool, schema=test_store.TEST_SCHEMA),
            StubExecutor(),  # type: ignore[arg-type]
            self.settings,
        )
        first = asyncio.create_task(self.engine.tick(utc(2026, 7, 28, 6)))
        await asyncio.wait_for(self.executor.started.wait(), timeout=10)
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        await self.tasks.reschedule(stored)
        second = await other.tick(
            datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        )
        release.set()
        await first
        self.assertEqual(['skipped'], [run.state for run in second])
        self.assertEqual([], other._executor.fired)  # type: ignore[attr-defined]
        # The lease of the declined claim does not stay.
        self.assertEqual([], await self._lease_rows(task.id))

    async def test_second_overlapping_run_is_skipped(self) -> None:
        release = self.executor.release = asyncio.Event()
        await self.tasks.create(
            helpers.build_task(
                trigger={'kind': 'interval', 'seconds': 1},
                next_run_at=utc(2026, 7, 28, 6),
                execution=models.ExecutionPolicy(
                    max_running_instances=1, misfire_grace_time=None
                ),
            )
        )
        first = asyncio.create_task(self.engine.tick(utc(2026, 7, 28, 6)))
        await asyncio.wait_for(self.executor.started.wait(), timeout=10)
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None
        await self.tasks.reschedule(stored)
        claimed = await self.tasks.get('nightly-recompute')
        assert claimed is not None
        second = await self.engine.tick(
            datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        )
        release.set()
        await first
        self.assertEqual(['skipped'], [run.state for run in second])
        # The history row carries the run ID of the claimed occurrence.
        self.assertEqual(
            str(tasks_repo.claim_run_id(claimed)), second[0].run_id
        )

    async def test_the_limit_skip_does_not_count_toward_disabling(
        self,
    ) -> None:
        # A target slower than its interval would otherwise disable itself
        # after `consecutive_skips_limit` firings.
        release = self.executor.release = asyncio.Event()
        task = await self.tasks.create(
            helpers.build_task(
                trigger={'kind': 'interval', 'seconds': 1},
                next_run_at=utc(2026, 7, 28, 6),
                consecutive_skips=2,
                execution=models.ExecutionPolicy(
                    max_running_instances=1, misfire_grace_time=None
                ),
            )
        )
        first = asyncio.create_task(self.engine.tick(utc(2026, 7, 28, 6)))
        await asyncio.wait_for(self.executor.started.wait(), timeout=10)
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        await self.tasks.reschedule(stored)
        await self.engine.tick(
            datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        )
        release.set()
        await first
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertTrue(stored.enabled)


class StreakTests(EngineTestCase):
    async def test_repeated_skips_disable_the_task(self) -> None:
        # A skip from the executor is an identity failure — the only kind the
        # limit is meant to catch.
        self.executor.state = 'skipped'
        task = helpers.build_task(
            next_run_at=utc(2026, 7, 28, 6), consecutive_skips=2
        )
        await self.tasks.create(task)
        await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertFalse(stored.enabled)

    async def test_skips_below_the_limit_leave_it_enabled(self) -> None:
        self.executor.state = 'skipped'
        task = helpers.build_task(
            next_run_at=utc(2026, 7, 28, 6), consecutive_skips=0
        )
        await self.tasks.create(task)
        await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertTrue(stored.enabled)
        self.assertEqual(1, stored.consecutive_skips)

    async def test_a_misfire_does_not_count_toward_disabling(self) -> None:
        # A task whose window was missed — a scheduler restart, a slow
        # target — must not be disabled: its identity is not in question.
        task = helpers.build_task(
            next_run_at=utc(2026, 7, 28, 6), consecutive_skips=2
        )
        await self.tasks.create(task)
        fired = await self.engine.tick(utc(2026, 7, 28, 8))
        self.assertEqual(['skipped'], [run.state for run in fired])
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertTrue(stored.enabled)
        self.assertEqual(2, stored.consecutive_skips)

    async def test_success_resets_the_skip_counter(self) -> None:
        task = helpers.build_task(
            next_run_at=utc(2026, 7, 28, 6), consecutive_skips=2
        )
        await self.tasks.create(task)
        await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertEqual(0, stored.consecutive_skips)
        self.assertTrue(stored.enabled)

    async def test_no_effect_streak_does_not_disable(self) -> None:
        self.executor.state = 'no_effect'
        task = helpers.build_task(
            slug='synthetic-delivery',
            identity=None,
            target=models.GatewayTarget(webhook_id='w-1', payload={}),
            next_run_at=utc(2026, 7, 28, 6),
            consecutive_no_effect=2,
        )
        await self.tasks.create(task)
        await self.engine.tick(utc(2026, 7, 28, 6, 0, 5))
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        self.assertTrue(stored.enabled)
        self.assertEqual(3, stored.consecutive_no_effect)


class SleepTests(EngineTestCase):
    async def test_delay_is_capped_by_the_poll_interval(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2099, 1, 1))
        )
        self.assertEqual(
            float(self.settings.poll_interval), await self.engine._delay()
        )

    async def test_delay_with_no_tasks(self) -> None:
        self.assertEqual(
            float(self.settings.poll_interval), await self.engine._delay()
        )

    async def test_overdue_task_means_no_delay(self) -> None:
        await self.tasks.create(
            helpers.build_task(next_run_at=utc(2020, 1, 1))
        )
        self.assertEqual(0.0, await self.engine._delay())

    async def test_notify_wakes_the_sleep_early(self) -> None:
        stop = asyncio.Event()
        self.engine.notify()
        await asyncio.wait_for(self.engine._sleep(stop), timeout=1)

    async def test_stop_ends_run_forever(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(self.engine.run_forever(stop))
        await asyncio.sleep(0.05)
        stop.set()
        self.engine.notify()
        await asyncio.wait_for(loop, timeout=2)

    async def test_a_slow_firing_does_not_hold_up_the_loop(self) -> None:
        # A target sitting on its timeout used to block every other task's
        # firing, because the loop awaited the whole tick before re-polling.
        stop = asyncio.Event()
        ticks = 0
        released = asyncio.Event()

        async def slow_tick(
            now: datetime.datetime | None = None,
        ) -> list[runs.Run]:
            nonlocal ticks
            ticks += 1
            self.engine.notify()
            if ticks >= 3:
                stop.set()
            await released.wait()
            return []

        self.engine.tick = slow_tick  # type: ignore[method-assign]
        self.engine.notify()
        loop = asyncio.create_task(self.engine.run_forever(stop))
        for _ in range(100):
            if ticks >= 3:
                break
            await asyncio.sleep(0.01)
        self.assertGreaterEqual(ticks, 3)
        released.set()
        await asyncio.wait_for(loop, timeout=2)

    async def test_the_loop_waits_for_ticks_in_flight_before_exiting(
        self,
    ) -> None:
        # Shutdown must not orphan a firing whose outcome is unrecorded.
        stop = asyncio.Event()
        finished = False

        async def slow_tick(
            now: datetime.datetime | None = None,
        ) -> list[runs.Run]:
            nonlocal finished
            stop.set()
            await asyncio.sleep(0.1)
            finished = True
            return []

        self.engine.tick = slow_tick  # type: ignore[method-assign]
        self.engine.notify()
        await asyncio.wait_for(self.engine.run_forever(stop), timeout=2)
        self.assertTrue(finished)

    async def test_a_failing_tick_does_not_stop_the_loop(self) -> None:
        stop = asyncio.Event()
        calls: list[int] = []

        async def failing_tick(
            now: datetime.datetime | None = None,
        ) -> list[runs.Run]:
            calls.append(1)
            # Wake immediately so the test does not wait out a poll interval.
            self.engine.notify()
            if len(calls) < 2:
                raise RuntimeError('transient')
            stop.set()
            return []

        self.engine.tick = failing_tick  # type: ignore[method-assign]
        self.engine.notify()
        await asyncio.wait_for(self.engine.run_forever(stop), timeout=2)
        self.assertGreaterEqual(len(calls), 2)


class SweepTests(EngineTestCase):
    """#1380: a `running` row that no replica holds is failed as lost."""

    async def _running(self, *, leased: bool) -> runs.Run:
        task = await self.tasks.create(helpers.build_task())
        # Now, not a fixed date: the table TTL drops rows 90 days old.
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        if leased:
            await self.tasks.acquire_lease(
                task.id,
                run_id=uuid.UUID(run.run_id),
                limit=1,
                ttl=datetime.timedelta(minutes=1),
            )
        await runs.record(run)
        return run

    async def _swept(self, run: runs.Run) -> bool:
        """Sweep, and return whether `run` was failed as lost."""
        return run.run_id in {
            lost.run_id for lost in await self.engine.sweep()
        }

    def _age_suspects(self) -> None:
        """Move each suspect's first sighting back by `SWEEP_INTERVAL`."""
        self.engine._suspects = {
            run_id: seen - engine.SWEEP_INTERVAL
            for run_id, seen in self.engine._suspects.items()
        }

    async def _stored(self, run: runs.Run) -> runs.Run:
        found = await runs.get(run.run_id)
        assert found is not None
        return found

    async def test_a_run_with_no_lease_fails_after_the_interval(
        self,
    ) -> None:
        run = await self._running(leased=False)
        self.assertFalse(await self._swept(run))
        self.assertFalse(await self._swept(run))
        self.assertEqual('running', (await self._stored(run)).state)
        self._age_suspects()
        self.assertTrue(await self._swept(run))
        found = await self._stored(run)
        self.assertEqual(
            ('failed', 'lost', 2),
            (found.state, found.error_type, found.row_version),
        )

    async def test_a_terminal_row_wins_over_a_later_lost_row(self) -> None:
        # The sink can insert the real row first and the `lost` row after;
        # ReplacingMergeTree keeps the last of two equal versions.
        run = await self._running(leased=False)
        await self.engine.sweep()
        self._age_suspects()
        with unittest.mock.patch.object(engine.iggy, 'publish'):
            lost = await self.engine.sweep()
        self.assertIn(run.run_id, {r.run_id for r in lost})
        await runs.record(runs.finish(run, 'succeeded'))
        for row in lost:
            await runs.record(row)
        self.assertEqual('succeeded', (await self._stored(run)).state)

    async def test_a_run_with_a_live_lease_stays_running(self) -> None:
        run = await self._running(leased=True)
        await self.engine.sweep()
        self._age_suspects()
        self.assertFalse(await self._swept(run))
        self.assertEqual('running', (await self._stored(run)).state)

    async def test_a_finished_run_is_not_swept(self) -> None:
        run = await self._running(leased=False)
        await self.engine.sweep()
        await runs.record(runs.finish(run, 'succeeded'))
        self._age_suspects()
        self.assertFalse(await self._swept(run))
        self.assertEqual('succeeded', (await self._stored(run)).state)

    async def test_a_suspect_stays_eligible_past_the_window(self) -> None:
        run = await self._running(leased=False)
        old = run.model_copy(
            update={
                'run_id': str(uuid.uuid4()),
                'fired_at': run.fired_at - datetime.timedelta(days=8),
            }
        )
        await runs.record(old)
        self.assertNotIn(old.run_id, {r.run_id for r in await runs.running()})
        self.assertIn(
            old.run_id,
            {r.run_id for r in await runs.running([old.run_id])},
        )

    async def test_sleep_wakes_for_the_next_sweep(self) -> None:
        self.engine._next_sweep = 0.0
        await asyncio.wait_for(self.engine._sleep(asyncio.Event()), 1)


class WiringTests(EngineTestCase):
    """The hook is what turns the process into a scheduler."""

    async def test_the_hook_fires_a_due_task(self) -> None:
        await self.tasks.create(
            helpers.build_task(
                slug='synthetic-delivery',
                identity=None,
                target=models.GatewayTarget(webhook_id='w-1', payload={}),
                next_run_at=datetime.datetime.now(datetime.UTC),
                execution=models.ExecutionPolicy(
                    retries=0, misfire_grace_time=None
                ),
            )
        )
        stored = None
        async with store.store_lifespan(), lifespans.engine_hook() as instance:
            self.assertIsInstance(instance, engine.Engine)
            for _ in range(100):
                stored = await self.tasks.get('synthetic-delivery')
                assert stored is not None
                if stored.last_run_at is not None:
                    break
                await asyncio.sleep(0.05)
        assert stored is not None
        # The delivery itself fails — nothing is listening on the gateway
        # port — but the firing is what this proves.
        self.assertIsNotNone(stored.last_run_at)

    async def test_shutdown_drains_the_ticks_in_flight(self) -> None:
        # `stop.set()` and `notify()` only schedule the loop's waiters to
        # resume, so cancelling straight afterwards would always tear
        # `run_forever` out of its sleep before it reached the post-loop
        # drain — abandoning a firing whose outcome is unrecorded, and
        # closing the shared httpx client out from under it.
        drained = asyncio.Event()

        async def slow_tick(
            _self: engine.Engine, now: datetime.datetime | None = None
        ) -> list[runs.Run]:
            del now
            await asyncio.sleep(0.1)
            drained.set()
            return []

        with unittest.mock.patch.object(engine.Engine, 'tick', slow_tick):
            async with store.store_lifespan(), lifespans.engine_hook():
                await asyncio.sleep(0.02)
        self.assertTrue(drained.is_set())

    async def test_shutdown_cancels_a_loop_that_will_not_drain(self) -> None:
        # The graceful wait is bounded: a tick that never returns must not
        # hold the process open past its termination grace period.
        async def stuck_tick(
            _self: engine.Engine, now: datetime.datetime | None = None
        ) -> list[runs.Run]:
            del now
            await asyncio.Event().wait()
            return []

        with (
            unittest.mock.patch.object(engine.Engine, 'tick', stuck_tick),
            unittest.mock.patch.object(
                lifespans, 'SHUTDOWN_DRAIN_TIMEOUT', 0.05
            ),
        ):
            async with store.store_lifespan(), lifespans.engine_hook():
                await asyncio.sleep(0.02)


class ListenTests(EngineTestCase):
    async def test_a_task_mutation_wakes_the_engine(self) -> None:
        async with self.engine.listening():
            await self.tasks.create(helpers.build_task())
            for _ in range(50):
                if self.engine._wake.is_set():
                    break
                await asyncio.sleep(0.05)
        self.assertTrue(self.engine._wake.is_set())


async def _dead_connect(*_args: object, **_kwargs: object) -> object:
    raise RuntimeError('postgres is down')


class ListenerReconnectTests(EngineTestCase):
    """A dropped subscription must come back, not end the process's."""

    async def test_a_failed_subscription_is_retried(self) -> None:
        # Before this, `_subscribe` logged and returned, so one transient
        # Postgres blip left the replica permanently cancel-deaf while cancels
        # kept being recorded -- a failure with no visible symptom.
        attempts = 0
        connected = asyncio.Event()

        async def flaky_connect(*_args: object, **_kwargs: object) -> object:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError('postgres is down')
            connected.set()
            raise asyncio.CancelledError

        with (
            unittest.mock.patch.object(engine, 'LISTEN_RETRY_MIN_DELAY', 0.01),
            unittest.mock.patch.object(
                engine.psycopg.AsyncConnection, 'connect', flaky_connect
            ),
        ):
            task = asyncio.create_task(
                self.engine._subscribe(
                    'ch',
                    lambda _payload: None,
                    'listener lost',
                )
            )
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        self.assertTrue(connected.is_set())
        self.assertGreaterEqual(attempts, 3)

    async def test_listening_does_not_wait_forever_for_postgres(
        self,
    ) -> None:
        # Waiting for `LISTEN` is bounded: with Postgres down, the replica
        # still starts and keeps retrying in the background.
        with (
            unittest.mock.patch.object(engine, 'LISTEN_READY_TIMEOUT', 0.05),
            unittest.mock.patch.object(
                engine.psycopg.AsyncConnection, 'connect', _dead_connect
            ),
            self.assertLogs(engine.LOGGER, 'WARNING') as logs,
        ):
            async with asyncio.timeout(2), self.engine.listening():
                pass
        self.assertIn('not live', '\n'.join(logs.output))

    async def test_shutdown_is_not_delayed_by_the_backoff(self) -> None:
        # `CancelledError` must propagate rather than be caught and slept on,
        # or a stop would wait out the retry delay.
        with (
            unittest.mock.patch.object(engine, 'LISTEN_RETRY_MIN_DELAY', 30.0),
            unittest.mock.patch.object(
                engine.psycopg.AsyncConnection, 'connect', _dead_connect
            ),
        ):
            task = asyncio.create_task(
                self.engine._subscribe(
                    'ch',
                    lambda _payload: None,
                    'listener lost',
                )
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
        self.assertTrue(task.done())
