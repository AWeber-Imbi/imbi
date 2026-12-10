"""The trigger loop.

Each tick claims every task that has come due, fires them concurrently under a
ceiling, and records what happened. Claiming is what makes this safe to run on
several replicas at once — see ``Tasks.claim_due`` and ADR 0001. Ticks overlap:
the loop spawns each one and keeps polling, so a slow target delays its own
task rather than every other task's.

Waking is a bounded sleep plus a ``LISTEN`` on the task channel. A missed
notification costs latency, not a missed run, because the bounded sleep
re-polls regardless.
"""

import asyncio
import contextlib
import datetime
import logging
import time
import uuid
from collections import abc

import psycopg
from psycopg import sql

from imbi.common import iggy
from imbi.common import settings as common_settings
from imbi.scheduler import executor as executor_module
from imbi.scheduler import models, runs, settings
from imbi.scheduler.store import tasks as tasks_repo

LOGGER = logging.getLogger(__name__)

#: Backoff bounds for re-establishing a lost `LISTEN` subscription. The floor
#: keeps a flapping connection from spinning; the ceiling keeps a replica from
#: sitting cancel-deaf for minutes after Postgres comes back.
LISTEN_RETRY_MIN_DELAY = 1.0
LISTEN_RETRY_MAX_DELAY = 30.0

#: How long a run lease holds without a renewal. `Engine._renew` renews
#: it three times in each TTL while the run continues, so only a replica
#: that dies lets it expire, and its task can run again after this time.
LEASE_TTL = datetime.timedelta(seconds=60)

#: How long `listening()` waits for its `LISTEN`s to be live before it gives
#: up waiting. Bounded so a replica still starts while Postgres is down.
LISTEN_READY_TIMEOUT = 5.0

#: How often `Engine.sweep` runs. A run is failed as lost only when two
#: sweeps in a row find it, so the terminal row of a run that just ended has
#: this long to reach ClickHouse before the sweep can write over it.
SWEEP_INTERVAL = 300.0


class Engine:
    """Claims due tasks and fires them."""

    def __init__(
        self,
        tasks: tasks_repo.Tasks,
        executor: executor_module.Executor,
        config: settings.Scheduler | None = None,
    ) -> None:
        self._tasks = tasks
        self._executor = executor
        self._settings = config or settings.Scheduler()
        self._semaphore = asyncio.Semaphore(self._settings.max_concurrent_runs)
        self._wake = asyncio.Event()
        # Runs this replica is executing, by run_id. A cancel request arrives
        # on every replica; only the one holding the run has something to
        # cancel, and this is how it knows.
        self._in_flight: dict[str, asyncio.Task[runs.Run]] = {}
        # Runs this replica cancelled on purpose. Without it, `_execute` could
        # not tell a requested cancellation from the loop being torn down or
        # the caller going away, and would report either as "cancelled".
        self._cancelling: set[str] = set()
        # Runs this replica has started on, from the first cancel check until
        # they end. A cancel for one that is not yet in `_in_flight` has no
        # task to cancel, so `_cancel_local` marks it in `_cancelling`.
        self._owned: set[str] = set()
        # Runs whose lease this replica could not keep. Another firing can
        # take the slot once the lease expires, so `_renew` stops the run.
        self._lost: set[str] = set()
        # Runs that a sweep found `running` with no live lease, and the
        # monotonic time it first found each.
        self._suspects: dict[str, float] = {}
        # When `run_forever` next starts a sweep; `_sleep` wakes for it.
        self._next_sweep = float('inf')

    async def tick(
        self, now: datetime.datetime | None = None
    ) -> list[runs.Run]:
        """Claim and fire everything due, returning the recorded runs."""
        moment = now or datetime.datetime.now(datetime.UTC)
        claimed = await self._tasks.claim_due(moment)
        if not claimed:
            return []
        LOGGER.debug('Claimed %d due task(s)', len(claimed))
        # `return_exceptions` is not optional here. `_execute` catches its own
        # failures, but the lease calls and the ClickHouse write in `_record`
        # do not, and a bare `gather` propagating one of those would cancel
        # every sibling firing in the same tick — including ones whose request
        # is already on the wire, whose effect would then land with no run row
        # ever written for it.
        results = await asyncio.gather(
            *(self._fire(task, moment) for task in claimed),
            return_exceptions=True,
        )
        fired: list[runs.Run] = []
        for task, result in zip(claimed, results, strict=True):
            if isinstance(result, BaseException):
                LOGGER.error(
                    'Unhandled error firing %s', task.slug, exc_info=result
                )
            elif result is not None:
                fired.append(result)
        return fired

    async def _fire(
        self, task: models.Task, moment: datetime.datetime
    ) -> runs.Run | None:
        """Fire one claimed task, recording whatever happens.

        The claim took a lease for this run ID (SCH-5): the firing takes it
        over, and a misfire releases it.
        """
        run_id = tasks_repo.claim_run_id(task)
        misfire = self._misfire_reason(task, moment)
        if misfire is not None:
            run = await self._decline(task, moment, misfire, run_id)
            await self._release(run_id)
            return run
        return await self._fire_under_lease(task, moment, run_id=run_id)

    async def run_now(
        self, task: models.Task, *, accountable: str | None = None
    ) -> runs.Run:
        """Fire `task` immediately, as ``POST /tasks/{slug}/run`` asks.

        The misfire check is skipped and only that: an on-demand run is by
        definition on time, but it is still a real firing, so it takes an
        execution slot, counts against this process's concurrency ceiling,
        resolves identity, and lands in history like any other.

        ``accountable`` replaces the task's accountable person for this run
        only; nothing stores it.
        """
        run = await self._fire_under_lease(
            task, datetime.datetime.now(datetime.UTC), accountable
        )
        if run is None:  # pragma: no cover - the lease path always records
            raise RuntimeError('on-demand run produced no record')
        return run

    async def dry_run(self, task: models.Task) -> executor_module.DryRun:
        """Report what firing `task` would do, without firing it.

        No lease and no semaphore: nothing is executed, so nothing needs a
        slot, and a dry run must stay available while every slot is busy --
        that is exactly when an operator wants it.
        """
        return await self._executor.dry_run(
            task, datetime.datetime.now(datetime.UTC)
        )

    async def _fire_under_lease(
        self,
        task: models.Task,
        moment: datetime.datetime,
        accountable: str | None = None,
        run_id: uuid.UUID | None = None,
    ) -> runs.Run | None:
        """Take a slot, execute, and record, whatever the outcome.

        The run_id is minted here, or by the claim, rather than inside the
        executor because the lease row carries it: a cancel request has to
        be able to name a firing before that firing has written anything.
        """
        run_id = run_id or uuid.uuid4()
        ttl = LEASE_TTL
        # Taken before the acquire: the lease expires no earlier than this
        # plus the TTL, so the renewal never assumes more time than it has.
        leased_at = time.monotonic()
        lease = await self._tasks.acquire_lease(
            task.id,
            run_id=run_id,
            limit=task.execution.max_running_instances,
            ttl=ttl,
        )
        if lease is None:
            # Two causes since the existence check landed, and they send an
            # operator to different places: a saturated ceiling is a live
            # concurrency question, while a vanished task means the firing
            # raced a delete and there is nothing to investigate.
            reason = (
                'max_running_instances already reached'
                if await self._tasks.get_by_id(task.id) is not None
                else 'the task was deleted before the firing could start'
            )
            return await self._decline(task, moment, reason, run_id)
        # Record before the release, and do not let a failed release stop
        # the record: the run would stay `running` in the history (SCH-2).
        # A lease that is not released expires at its TTL.
        if time.monotonic() - leased_at >= ttl.total_seconds():
            # The wait for the lock used the whole lease: a second firing
            # can already hold the slot, so this one must not start.
            LOGGER.error(
                'The lease of run %s expired before it started', run_id
            )
            try:
                return await self._record(
                    task,
                    runs.finish(
                        runs.start(task, moment, run_id=run_id),
                        'failed',
                        runs.Outcome(
                            error_type='lease_lost',
                            error_message='stopped (lease lost) before the '
                            'request was sent',
                        ),
                    ),
                )
            finally:
                await self._release(run_id)
        renewing = asyncio.create_task(self._renew(run_id, ttl, leased_at))
        try:
            run = await self._execute(task, moment, run_id, accountable)
            return await self._record(task, run)
        finally:
            renewing.cancel()
            await self._release(run_id)

    async def _release(self, run_id: uuid.UUID) -> None:
        """Release the lease of `run_id`, and only log a failure: the
        lease expires at its TTL."""
        try:
            await self._tasks.release_lease(run_id)
        except Exception:
            LOGGER.exception('Failed to release the lease of run %s', run_id)

    async def _renew(
        self, run_id: uuid.UUID, ttl: datetime.timedelta, leased_at: float
    ) -> None:
        """Keep the lease of `run_id` live while the run continues (SCH-4).

        No fixed TTL is a bound on one firing: the backoff between
        attempts, a re-authentication, and the wait for a slot add to it.
        Without a renewal, a long run lost its lease, and a second firing
        started while it ran.

        When the lease is gone, or no renewal can land before it expires,
        the run stops: a second firing can take the slot after the expiry,
        and the two must not overlap beyond ``max_running_instances``.
        A renewal that stalls (pool checkout, a locked row) is cut off when
        the lease expires, and counts as a failure.

        ``leased_at`` is the monotonic time taken before the lease was set.
        """
        ttl_seconds = ttl.total_seconds()
        interval = ttl_seconds / 3
        # The first interval counts from the lease, not from now: a slow
        # acquire leaves less of the TTL, so the first renewal comes sooner.
        delay = max(0.0, leased_at + interval - time.monotonic())
        while True:
            await asyncio.sleep(delay)
            delay = interval
            attempt_at = time.monotonic()
            try:
                async with asyncio.timeout(
                    ttl_seconds - attempt_at + leased_at
                ):
                    renewed = await self._tasks.renew_lease(run_id, ttl)
                if renewed:
                    leased_at = attempt_at
                    continue
                LOGGER.error('The lease of run %s is gone', run_id)
            except Exception:
                LOGGER.exception('Failed to renew the lease of run %s', run_id)
                if time.monotonic() + interval - leased_at < ttl_seconds:
                    continue
            self._lose(str(run_id))
            return

    def _lose(self, run_id: str) -> None:
        """Stop `run_id`, whose lease this replica cannot keep."""
        if run_id not in self._owned:
            return
        self._lost.add(run_id)
        pending = self._in_flight.get(run_id)
        if pending is not None:
            LOGGER.warning('Stopping run %s: its lease is lost', run_id)
            pending.cancel()

    async def _execute(
        self,
        task: models.Task,
        moment: datetime.datetime,
        run_id: uuid.UUID,
        accountable: str | None = None,
    ) -> runs.Run:
        """Run the firing as a cancellable task, and classify how it ended."""
        key = str(run_id)
        # From here on, a cancel NOTIFY for this run is kept in `_cancelling`
        # even before the run is in `_in_flight`. Postgres sends a NOTIFY only
        # after the cancel commits, so the flag check below catches any cancel
        # that committed before this point, and `_cancelling` catches the rest:
        # during the check, while queued for a slot, or before the call.
        # A NOTIFY is lost while the listener is down, so the flag is read
        # again once the slot is granted: a run can wait in the semaphore for
        # as long as the ceiling is saturated. `_cancelling` is checked after
        # that read, so a NOTIFY that arrives during it is not lost.
        self._owned.add(key)
        try:
            if await self._tasks.cancel_requested(run_id):
                return self._cancelled_run(task, moment, run_id, started=False)
            async with self._semaphore:
                # `_lost` is read after the await: the lease can be lost
                # while the read is pending, before any executor exists.
                if (
                    await self._tasks.cancel_requested(run_id)
                    or key in self._lost
                    or key in self._cancelling
                ):
                    return self._cancelled_run(
                        task, moment, run_id, started=False
                    )
                pending = asyncio.create_task(
                    self._executor.execute(
                        task, moment, run_id=run_id, accountable=accountable
                    )
                )
                self._in_flight[key] = pending
                try:
                    return await pending
                except asyncio.CancelledError:
                    if key not in self._cancelling and key not in self._lost:
                        # Not a cancel request: the loop is being torn down, or
                        # whoever awaited this went away. Swallowing it would
                        # report a phantom cancellation and break the caller's
                        # cancellation, so it propagates.
                        raise
                    LOGGER.info(
                        'Run %s cancelled while firing %s', key, task.slug
                    )
                    return self._cancelled_run(
                        task, moment, run_id, started=True
                    )
                except Exception:
                    # A crash here would silently drop the firing, so record it
                    # as a failure rather than letting the gather propagate.
                    LOGGER.exception('Unhandled error firing %s', task.slug)
                    return runs.finish(
                        runs.start(task, moment, run_id=run_id),
                        'failed',
                        runs.Outcome(
                            error_type='internal',
                            error_message='unhandled scheduler error',
                        ),
                    )
                finally:
                    self._in_flight.pop(key, None)
        finally:
            self._owned.discard(key)
            self._cancelling.discard(key)
            self._lost.discard(key)

    def _cancelled_run(
        self,
        task: models.Task,
        moment: datetime.datetime,
        run_id: uuid.UUID,
        *,
        started: bool,
    ) -> runs.Run:
        """Return the terminal record for a cancelled firing.

        The message distinguishes the two cases because they differ in what
        the operator still has to check. Cancelling before the call means
        nothing happened. Cancelling during it means the request was already
        on the wire: the target may have acted and the response was simply
        never read, so claiming nothing happened would be a lie.

        A run stopped by a lost lease is a failure, not a cancel: nobody
        asked for it.
        """
        lost = str(run_id) in self._lost
        verb = 'stopped (lease lost)' if lost else 'cancelled'
        message = (
            f'{verb} after the request was sent; the target may have '
            'already acted on it'
            if started
            else f'{verb} before the request was sent'
        )
        return runs.finish(
            runs.start(task, moment, run_id=run_id),
            'failed' if lost else 'cancelled',
            runs.Outcome(
                error_type='lease_lost' if lost else 'cancelled',
                error_message=message,
            ),
        )

    async def cancel(self, run_id: str) -> bool:
        """Ask for `run_id` to stop, wherever it is running.

        Reports whether a lease existed to cancel. The local task is not
        cancelled here: ``request_cancel`` notifies every replica including
        this one, so the listener does it, and cancellation takes one path
        whether the caller happened to reach the replica running the job.
        """
        return await self._tasks.request_cancel(run_id)

    def _cancel_local(self, run_id: str) -> None:
        """Cancel `run_id` if this replica is the one running it.

        Marked as ours before it is cancelled, so ``_execute`` can tell this
        apart from a cancellation it did not ask for.
        """
        if run_id not in self._owned:
            return
        self._cancelling.add(run_id)
        pending = self._in_flight.get(run_id)
        if pending is not None:
            LOGGER.info('Cancelling in-flight run %s', run_id)
            pending.cancel()

    async def _recheck_cancels(self) -> None:
        """Enforce cancels whose ``NOTIFY`` was lost while not listening.

        Called once the cancel ``LISTEN`` is live: a cancel that commits after
        that arrives as a ``NOTIFY``, and this read catches any before it.
        """
        for run_id in list(self._owned):
            if await self._tasks.cancel_requested(uuid.UUID(run_id)):
                self._cancel_local(run_id)

    async def _decline(
        self,
        task: models.Task,
        moment: datetime.datetime,
        reason: str,
        run_id: uuid.UUID,
    ) -> runs.Run:
        """Record a firing the engine itself declined to make.

        The outcome counters are deliberately left untouched. The
        consecutive-skip streak exists to disable a task whose principal can
        no longer be established (PRD 9.1.4); an instance-limit or misfire
        skip says nothing about the task's identity, so counting it would
        permanently disable a task whose only fault is a slow target or a
        scheduler that was down. Resetting the streak would be just as wrong —
        it would let an unresolvable task escape the limit by misfiring — so
        neither counter moves.

        The history write cannot propagate, for the reason given on
        :meth:`_record`: the decline is already decided by the time this runs,
        so raising would discard the `Run` describing it. `tick` would absorb
        that, but ``POST /tasks/{slug}/run`` reaches here through
        `_fire_under_lease` with nothing in between, and would answer 500 for
        what is really a successful — if negative — outcome.
        """
        LOGGER.info('Skipping %s: %s', task.slug, reason)
        run = runs.skipped(task, moment, reason, run_id=run_id)
        try:
            await runs.record(run)
        except Exception:
            LOGGER.exception(
                'Failed to record the declined run %s for %s',
                run.run_id,
                task.slug,
            )
        return run

    def _misfire_reason(
        self, task: models.Task, moment: datetime.datetime
    ) -> str | None:
        """Return why a firing is too late to run, if it is.

        Coalescing needs no separate handling: one claim per due timestamp
        means a task that fell far behind fires once on catch-up rather than
        once per interval it missed.
        """
        grace = task.execution.misfire_grace_time
        if grace is None or task.next_run_at is None:
            return None
        lateness = (moment - task.next_run_at).total_seconds()
        if lateness > grace:
            return f'misfired: {int(lateness)}s late, grace is {grace}s'
        return None

    async def _record(self, task: models.Task, run: runs.Run) -> runs.Run:
        """Persist a run and update the task's outcome counters.

        The two writes hit different databases and do not depend on each
        other, so they go out together — the run stays counted against the
        concurrency ceiling until both land.

        Neither write is allowed to propagate. The firing has already happened
        against the real target by the time this runs, so raising here would
        turn a delivered action into a 500 from ``POST /tasks/{slug}/run`` and
        lose the `Run` the caller needs. A failed `runs.record` also leaves the
        executor's `running` row unsuperseded, which is exactly the case an
        operator has to be told about rather than have hidden by a traceback.
        """
        results = await asyncio.gather(
            runs.record(run),
            self._tasks.record_outcome(
                task.id,
                skipped=run.state == 'skipped',
                no_effect=run.state == 'no_effect',
            ),
            return_exceptions=True,
        )
        for label, result in zip(
            ('run history', 'outcome counters'), results, strict=True
        ):
            if isinstance(result, BaseException):
                LOGGER.error(
                    'Failed to persist %s for run %s of %s',
                    label,
                    run.run_id,
                    task.slug,
                    exc_info=result,
                )
        await self._apply_limits(task, run)
        return run

    async def _apply_limits(self, task: models.Task, run: runs.Run) -> None:
        """Disable or flag a task whose streak has hit a limit.

        A run of skips means the task can no longer establish its principal,
        so it is disabled. A run of `no_effect` is
        flagged but not disabled: intermittent no-ops are legitimate when the
        gateway's rules are conditional.
        """
        if run.state == 'skipped':
            streak = task.consecutive_skips + 1
            if streak >= self._settings.consecutive_skips_limit:
                LOGGER.warning(
                    'Disabling %s after %d consecutive skipped runs',
                    task.slug,
                    streak,
                )
                await self._tasks.set_enabled(task.id, enabled=False)
        elif run.state == 'no_effect':
            streak = task.consecutive_no_effect + 1
            if streak >= self._settings.consecutive_no_effect_limit:
                LOGGER.warning(
                    '%s has had %d consecutive runs with no effect; the '
                    'target webhook may not match anything',
                    task.slug,
                    streak,
                )

    async def sweep(self) -> list[runs.Run]:
        """Fail each `running` run that no replica runs (#1380).

        Its replica died, or `_record` could not publish the terminal row.
        The runs are read before the leases: a run that starts between the
        two reads has its lease by then, so it is not a suspect. A run is
        failed only when it has had no lease for `SWEEP_INTERVAL`, because
        the terminal row of a run that just ended can still be on its way to
        ClickHouse. The `lost` row is version + 1 and a real terminal row is
        version + 2 (`runs.finish`), so a late real row still wins. Each
        replica writes the same row, so many can sweep.
        """
        running = await runs.running(self._suspects)
        live = await self._tasks.live_run_ids()
        now = time.monotonic()
        self._suspects = {
            run.run_id: self._suspects.get(run.run_id, now)
            for run in running
            if run.run_id not in live
        }
        lost = [
            runs.finish(
                run,
                'failed',
                runs.Outcome(
                    error_type='lost',
                    error_message='no scheduler replica holds this run; the '
                    'target may have already acted on it',
                ),
            ).model_copy(update={'row_version': run.row_version + 1})
            for run in running
            if now - self._suspects.get(run.run_id, now) >= SWEEP_INTERVAL
        ]
        for run in lost:
            LOGGER.warning(
                'Failing lost run %s of %s', run.run_id, run.task_slug
            )
        if lost:
            await iggy.publish(runs.STREAM, runs.TOPIC, [*lost])
        return lost

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Tick until `stop` is set, and sweep every `SWEEP_INTERVAL`."""
        LOGGER.info('Scheduler engine started')
        ticks: set[asyncio.Task[list[runs.Run]]] = set()

        def spawn(
            step: 'abc.Callable[[], abc.Awaitable[list[runs.Run]]]',
            label: str,
        ) -> None:
            task = asyncio.create_task(self._guarded(step, label))
            ticks.add(task)
            task.add_done_callback(ticks.discard)

        self._next_sweep = time.monotonic()
        while not stop.is_set():
            if time.monotonic() >= self._next_sweep:
                self._next_sweep = time.monotonic() + SWEEP_INTERVAL
                spawn(self.sweep, 'Sweep')
            # Cleared before the tick, not before the sleep: a notification
            # that lands *during* a tick must survive into the next sleep, or
            # a task mutation would wait out a full poll interval.
            self._wake.clear()
            # Spawned rather than awaited. A tick awaits every firing it
            # claimed, so one target sitting on its full timeout and retry
            # budget would otherwise hold up every other task's firing for
            # minutes. Overlapping ticks are safe: claiming advances
            # `next_run_at` inside its own transaction, and the instance limit
            # is a lease in Postgres rather than a property of one tick.
            spawn(self.tick, 'Tick')
            await self._sleep(stop)
        if ticks:
            LOGGER.info('Waiting on %d tick(s) in flight', len(ticks))
            await asyncio.gather(*ticks, return_exceptions=True)
        LOGGER.info('Scheduler engine stopped')

    @staticmethod
    async def _guarded(
        step: 'abc.Callable[[], abc.Awaitable[list[runs.Run]]]', label: str
    ) -> list[runs.Run]:
        """Run `step`, keeping a failure from taking the loop down."""
        try:
            return await step()
        except Exception:
            LOGGER.exception('%s failed; continuing', label)
            return []

    async def _sleep(self, stop: asyncio.Event) -> None:
        """Wait until the next firing or sweep is due, a change lands, or
        stop."""
        delay = min(
            await self._delay(),
            max(0.0, self._next_sweep - time.monotonic()),
        )
        if self._wake.is_set():
            return
        waiters = [
            asyncio.create_task(stop.wait()),
            asyncio.create_task(self._wake.wait()),
        ]
        try:
            await asyncio.wait(
                waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
            # Awaited, not just cancelled: a cancelled task that is never
            # retrieved leaves the loop to report "Task was destroyed but it
            # is pending" at shutdown, which reads as a scheduler bug in the
            # logs of an otherwise clean stop.
            await asyncio.gather(*waiters, return_exceptions=True)

    async def _delay(self) -> float:
        """Return how long to sleep, bounded by the poll interval."""
        ceiling = float(self._settings.poll_interval)
        due = await self._tasks.next_due_at()
        if due is None:
            return ceiling
        remaining = (due - datetime.datetime.now(datetime.UTC)).total_seconds()
        return max(0.0, min(ceiling, remaining))

    def notify(self) -> None:
        """Wake the loop early, e.g. after a task mutation."""
        self._wake.set()

    @contextlib.asynccontextmanager
    async def listening(self) -> 'abc.AsyncGenerator[None]':
        """Listen for task changes and cancel requests within the block.

        A connection each rather than two ``LISTEN``s on one: cancels carry a
        payload and mean "stop this run", so they must not queue behind the
        task channel's backlog. Each is a direct connection (``session_url``),
        not one from the pool: ``LISTEN`` does not work through PgBouncer in
        transaction mode.

        The block starts only once both ``LISTEN``s are live, because a
        ``NOTIFY`` sent before then is lost. The wait is bounded by
        `LISTEN_READY_TIMEOUT`.
        """
        ready = [asyncio.Event(), asyncio.Event()]
        watchers = [
            asyncio.create_task(
                self._subscribe(
                    tasks_repo.NOTIFY_CHANNEL,
                    lambda _: self.notify(),
                    # Losing this one degrades latency, not correctness: the
                    # bounded sleep keeps polling.
                    'Task change listener stopped',
                    ready[0],
                )
            ),
            asyncio.create_task(
                self._subscribe(
                    tasks_repo.CANCEL_CHANNEL,
                    self._cancel_local,
                    # Losing this one costs correctness: a cancel would be
                    # recorded and never enforced.
                    'Cancel listener stopped; cancel requests reaching this '
                    'replica will be recorded but not enforced',
                    ready[1],
                    self._recheck_cancels,
                )
            ),
        ]
        try:
            try:
                async with asyncio.timeout(LISTEN_READY_TIMEOUT):
                    await asyncio.gather(*(event.wait() for event in ready))
            except TimeoutError:
                LOGGER.warning(
                    'LISTEN not live after %ss; starting anyway',
                    LISTEN_READY_TIMEOUT,
                )
            yield
        finally:
            for watcher in watchers:
                watcher.cancel()
            for watcher in watchers:
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher

    async def _subscribe(
        self,
        channel: str,
        handler: 'abc.Callable[[str], None]',
        failure_message: str,
        ready: asyncio.Event | None = None,
        on_live: 'abc.Callable[[], abc.Awaitable[None]] | None' = None,
    ) -> None:
        """Call `handler` with each payload delivered on `channel`.

        Sets `ready`, if given, once the first ``LISTEN`` is live. Awaits
        `on_live`, if given, each time a ``LISTEN`` goes live, to catch up on
        what was sent while it was down.

        Reconnects rather than returning on failure. Swallowing the error and
        stopping meant one transient Postgres blip ended the subscription for
        the life of the process -- and on the cancel channel that is not a
        degradation an operator would notice, because cancels keep being
        recorded and simply stop being enforced on this replica.

        A failure is still never raised: taking the process down over a lost
        listener would stop far more work than it saves. The backoff exists so
        a Postgres that is down does not turn into a hot reconnect loop, and
        `CancelledError` still propagates untouched so shutdown stays prompt
        rather than waiting out a sleep.
        """
        url = common_settings.Postgres().session_url
        delay = LISTEN_RETRY_MIN_DELAY
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    url, autocommit=True
                ) as conn:
                    await conn.execute(
                        sql.SQL('LISTEN {channel}').format(
                            channel=sql.Identifier(channel)
                        )
                    )
                    # Reset only once the subscription is actually live, so a
                    # connection that fails during `LISTEN` still backs off.
                    delay = LISTEN_RETRY_MIN_DELAY
                    if ready is not None:
                        ready.set()
                    if on_live is not None:
                        # Intended: a failure drops LISTEN; the retry reruns.
                        await on_live()
                    async for notice in conn.notifies():
                        handler(notice.payload)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception('%s; retrying in %ss', failure_message, delay)
            else:
                # `notifies()` ended without an error -- the server closed the
                # connection cleanly. Still a lost subscription.
                LOGGER.warning(
                    '%s: the notification stream ended; retrying in %ss',
                    failure_message,
                    delay,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, LISTEN_RETRY_MAX_DELAY)
