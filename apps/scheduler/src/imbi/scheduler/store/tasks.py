"""Task repository.

The interesting method is :meth:`Tasks.claim_due`. Single firing across
replicas is a property of one statement — ``FOR UPDATE SKIP LOCKED`` — rather
than of a distributed lock: two replicas running it concurrently receive
disjoint task sets, and the claiming transaction advances ``next_run_at``
before committing, so a firing is consumed exactly once. See ADR 0001.
"""

import copy
import datetime
import logging
import types
import typing
import uuid
from collections import abc

import psycopg
import psycopg_pool
from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.common import pauses, relational
from imbi.scheduler import identity, models, settings

LOGGER = logging.getLogger(__name__)


class UnresolvableIdentity(ValueError):
    """A task names a principal the scheduler could never run as."""


class DuplicateSlug(ValueError):
    """A task with this slug already exists in the organization, or a
    lookup without an organization found more than one task.

    Typed here rather than left as `psycopg.errors.UniqueViolation` for the
    endpoint to catch, so the store keeps owning its own constraints:
    `tasks_slug_organization_id_key` is declared in `schemata.toml`, and a
    caller should not have to know psycopg to handle it. Same shape as
    :class:`UnresolvableIdentity`.
    """


#: Channel the engine listens on so a task mutation wakes it immediately.
NOTIFY_CHANNEL = 'scheduler_tasks'

#: Channel carrying a run_id every replica should try to cancel. Separate from
#: `NOTIFY_CHANNEL` because it carries a payload and means "act on this run",
#: not "re-read the table".
CANCEL_CHANNEL = 'scheduler_cancels'

#: Columns in the order the model reads them back.
COLUMNS = (
    'id',
    'slug',
    'name',
    'description',
    'organization',
    'organization_id',
    'enabled',
    'kind',
    'trigger',
    'timezone',
    'identity',
    'target',
    'execution',
    'tags',
    'created_by',
    'updated_by',
    'created_at',
    'updated_at',
    'last_run_at',
    'next_run_at',
    'consecutive_skips',
    'consecutive_no_effect',
)

#: Columns holding JSON documents rather than scalars.
_JSON_COLUMNS = frozenset({'trigger', 'identity', 'target', 'execution'})

DEFAULT_CLAIM_LIMIT = 100

#: How long the lease that a claim takes holds before the engine takes it
#: over. Only a replica that dies between the two reaches it.
CLAIM_LEASE_TTL = datetime.timedelta(minutes=5)


def claim_run_id(task: models.Task) -> uuid.UUID:
    """Return the run ID of the firing that a claim of `task` starts.

    `task` is as :meth:`Tasks.claim_due` returns it: its ``next_run_at``
    is the occurrence that the claim took. One ID per occurrence, so the
    engine finds the lease of the claim without one more read.
    """
    return uuid.uuid5(task.id, str(task.next_run_at))


class Tasks:
    """Repository over ``<schema>.tasks``."""

    def __init__(
        self,
        pool: psycopg_pool.AsyncConnectionPool[
            psycopg.AsyncConnection[typing.Any]
        ],
        schema: str | None = None,
    ) -> None:
        self._pool = pool
        #: The pause row of the scheduler (ADR 0034); tests set their own.
        self.pause_service = 'scheduler'
        # Deliberately not `get_settings()`: this reads `schema_name`, and the
        # store tests relocate the schema per case by setting
        # IMBI_SCHEDULER_SCHEMA, which a cached instance would not see. Built
        # once per repository, so the parse costs nothing per request.
        self._settings = settings.Scheduler()
        self._schema = schema or self._settings.schema_name
        #: When set, the reads see only the tasks of these organizations.
        self.organization_ids: list[str] | None = None

    def scoped(self, organization_ids: abc.Iterable[str]) -> typing.Self:
        """Return a copy whose reads see only the tasks of
        `organization_ids`. A task with no organization is not seen."""
        scoped = copy.copy(self)
        scoped.organization_ids = list(organization_ids)
        return scoped

    def _scope(self) -> tuple[sql.Composable, list[typing.Any]]:
        """Return the condition of :meth:`scoped`, and its parameter."""
        if self.organization_ids is None:
            return sql.SQL('TRUE'), []
        return sql.SQL('organization_id = ANY(%s)'), [self.organization_ids]

    @property
    def _table(self) -> sql.Identifier:
        return sql.Identifier(self._schema, 'tasks')

    @property
    def _leases(self) -> sql.Identifier:
        return sql.Identifier(self._schema, 'run_leases')

    def _columns(self) -> sql.Composed:
        return sql.SQL(', ').join(sql.Identifier(col) for col in COLUMNS)

    async def create(self, task: models.Task) -> models.Task:
        """Insert `task`, returning it as stored.

        Raises `UnresolvableIdentity` for an identity that fire time would
        refuse, so the caller can answer 422 rather than store a task that
        skips every firing. Not a model validator: the same check would then
        run on every read, and a change to the check would make
        already-stored tasks unloadable instead of merely unrunnable.

        Raises `relational.OrganizationDeleted` when a delete of the
        organization committed first: an organization delete counts the
        tasks of the organization, so it must not miss one (SCH-3).
        """
        reason = identity.unresolvable(task.identity)
        if reason is not None:
            raise UnresolvableIdentity(reason)
        statement = sql.SQL(
            'INSERT INTO {table} ({columns}) VALUES ({values})'
            ' RETURNING {columns}'
        ).format(
            table=self._table,
            columns=self._columns(),
            values=sql.SQL(', ').join(sql.Placeholder() * len(COLUMNS)),
        )
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await _lock_organization(conn, task.organization_id)
                row = await self._fetch_one(conn, statement, _as_params(task))
                await self._notify(conn)
        except psycopg.errors.UniqueViolation as err:
            # `tasks_slug_organization_id_key`. Re-POSTing an existing slug is
            # a conflict the caller can act on, not a server fault --
            # unhandled it reached the endpoint as a 500.
            raise DuplicateSlug(
                f'a task with slug {task.slug!r} already exists'
            ) from err
        if row is None:  # pragma: no cover - RETURNING always yields a row
            raise RuntimeError('insert returned no row')
        return row

    async def get(
        self, slug: str, organization: str | None = None
    ) -> models.Task | None:
        """Return the task with `slug`, if it exists.

        A slug is unique only in each organization. ``organization``, the
        organization slug, selects the task of that organization, else the
        task of no organization with the slug (a system task, which the
        organization's job list also shows). Without ``organization``, the
        slug must name one task in the scope, else :class:`DuplicateSlug`.
        """
        scope, params = self._scope()
        statement = sql.SQL(
            'SELECT {columns} FROM {table} WHERE slug = %s'
            ' AND (%s::text IS NULL OR organization = %s'
            ' OR organization IS NULL) AND {scope}'
            ' ORDER BY organization IS NULL LIMIT 2'
        ).format(columns=self._columns(), table=self._table, scope=scope)
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                statement, (slug, organization, organization, *params)
            )
            found = await cursor.fetchall()
        if organization is None and len(found) > 1:
            raise DuplicateSlug(
                f'more than one task has the slug {slug!r};'
                ' give the organization'
            )
        return _as_task(found[0]) if found else None

    async def get_by_id(self, task_id: uuid.UUID) -> models.Task | None:
        """Return the task with `task_id`, if it exists."""
        return await self._fetch_by('id', task_id)

    async def _fetch_by(
        self, column: str, value: typing.Any
    ) -> models.Task | None:
        """Return the single task whose `column` equals `value`."""
        scope, params = self._scope()
        statement = sql.SQL(
            'SELECT {columns} FROM {table} WHERE {column} = %s AND {scope}'
        ).format(
            columns=self._columns(),
            table=self._table,
            column=sql.Identifier(column),
            scope=scope,
        )
        async with self._pool.connection() as conn:
            return await self._fetch_one(conn, statement, (value, *params))

    async def search(
        self,
        *,
        organization: str | None = None,
        kind: str | None = None,
        enabled: bool | None = None,
        tag: str | None = None,
        include_unscoped: bool = False,
    ) -> list[models.Task]:
        """Return tasks matching every filter supplied.

        With `include_unscoped`, the `organization` filter also matches
        the tasks of no organization. The scope still applies, so only a
        caller that can see those tasks gets them.
        """
        scope, params = self._scope()
        conditions: list[sql.Composable] = [scope]
        if organization is not None:
            conditions.append(
                sql.SQL('(organization = %s OR organization IS NULL)')
                if include_unscoped
                else sql.SQL('organization = %s')
            )
            params.append(organization)
        for column, value in (
            ('kind', kind),
            ('enabled', enabled),
        ):
            if value is not None:
                conditions.append(
                    sql.SQL('{col} = %s').format(col=sql.Identifier(column))
                )
                params.append(value)
        if tag is not None:
            conditions.append(sql.SQL('%s = ANY(tags)'))
            params.append(tag)
        where = (
            sql.SQL(' WHERE ') + sql.SQL(' AND ').join(conditions)
            if conditions
            else sql.SQL('')
        )
        statement = (
            sql.SQL('SELECT {columns} FROM {table}').format(
                columns=self._columns(), table=self._table
            )
            + where
            + sql.SQL(' ORDER BY slug')
        )
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(statement, params)
            found = await cursor.fetchall()
        return [_as_task(row) for row in found]

    async def update(
        self,
        task: models.Task,
        *,
        before: models.Task,
        organization_id: str | None | types.EllipsisType = ...,
    ) -> models.Task | None:
        """Write the columns where `task` differs from `before`, the task
        as the caller read it, and refresh `updated_at`.

        Only the changed columns: the engine and pause or resume change
        other columns (the schedule, the run times, the outcome counters,
        ``enabled``) between the read of the caller and this write. A write
        of the old values would fire one occurrence again or undo a pause
        (SCH-1).

        Raises `UnresolvableIdentity` on the same terms as :meth:`create`.
        The invariant is that no path into this table can leave a task in a
        state fire time would refuse, and an update is such a
        path. `patch_task` checks this too, but that made the guarantee a
        property of one caller rather than of the store -- so a second caller,
        or a future one, would silently not have it.

        ``organization_id``, when given, must be the organization of the
        stored task when the statement runs (as in :meth:`set_enabled`),
        else nothing changes and the return is ``None``. It is not the
        organization that `task` writes: a patch can move the task.
        """
        reason = identity.unresolvable(task.identity)
        if reason is not None:
            raise UnresolvableIdentity(reason)
        updated = task.model_copy(
            update={'updated_at': datetime.datetime.now(datetime.UTC)}
        )
        new, old = (
            updated.model_dump(mode='json'),
            before.model_dump(mode='json'),
        )
        written = [col for col in COLUMNS if new[col] != old[col]]
        values: dict[str, typing.Any] = dict(
            zip(COLUMNS, _as_params(updated), strict=True)
        )
        # The firing time of the caller follows from the ``enabled`` that
        # it read. A pause or resume between the read and this write
        # changes that, so the firing time then follows from the stored
        # ``enabled``: a resumed task with no firing time never fires.
        rescheduled = 'enabled' not in written and bool(
            {'next_run_at', 'trigger', 'timezone'}.intersection(written)
        )
        assigned = [
            (
                sql.SQL('{col} = %s').format(col=sql.Identifier(col)),
                [values[col]],
            )
            for col in written
            if col != 'next_run_at' or not rescheduled
        ]
        if rescheduled:
            # When `enabled` did not change, what the caller wrote, else
            # the stored value (which the engine can have advanced).
            same, same_params = (
                (sql.SQL('%s'), [values['next_run_at']])
                if 'next_run_at' in written
                else (sql.SQL('next_run_at'), [])
            )
            assigned.append(
                (
                    sql.SQL(
                        'next_run_at = CASE WHEN enabled = %s THEN {same}'
                        ' WHEN enabled THEN %s END'
                    ).format(same=same),
                    [
                        before.enabled,
                        *same_params,
                        updated.next_fire_time(
                            datetime.datetime.now(datetime.UTC)
                        ),
                    ],
                )
            )
        assignments = sql.SQL(', ').join(part for part, _ in assigned)
        statement = sql.SQL(
            'UPDATE {table} SET {assignments} WHERE id = %s'
            ' AND (%s OR organization_id IS NOT DISTINCT FROM %s)'
            ' RETURNING {columns}'
        ).format(
            table=self._table,
            assignments=assignments,
            columns=self._columns(),
        )
        any_org = organization_id is ...
        params = [
            *(param for _, part_params in assigned for param in part_params),
            updated.id,
            any_org,
            None if any_org else organization_id,
        ]
        try:
            async with self._pool.connection() as conn, conn.transaction():
                # A move: as in create, the delete of the new organization
                # must not miss the task.
                if 'organization_id' in written:
                    await _lock_organization(conn, updated.organization_id)
                row = await self._fetch_one(conn, statement, params)
                await self._notify(conn)
        except psycopg.errors.UniqueViolation as err:
            # A move to an organization that has a task with this slug.
            raise DuplicateSlug(
                f'a task with slug {task.slug!r} already exists'
                f' in {task.organization!r}'
            ) from err
        return row

    async def delete(
        self,
        slug: str,
        *,
        organization_id: str | None | types.EllipsisType = ...,
        task_id: uuid.UUID | None = None,
    ) -> bool:
        """Delete the task with `slug`, reporting whether it existed.

        ``organization_id``, when given, must be the organization of the
        task (as in :meth:`set_enabled`), else nothing is deleted and the
        return is ``False``. The row lock holds a concurrent move until
        the delete commits. ``task_id``, when given, must be the ID of the
        task, so a task that was deleted and made again with the same slug
        is not deleted.

        The task's leases go with it. There is no foreign key to cascade —
        the tables are created `IF NOT EXISTS`, so adding one would not reach
        an environment that already has them — and a lease outlives its task
        otherwise, since nothing else ever deletes by `task_id`.

        Under :meth:`acquire_lease`'s advisory lock, not merely in one
        transaction. Deleting the rows atomically is not enough on its own: a
        firing that acquires a lease *after* the delete commits would insert a
        row for a task that no longer exists, and because the expired-lease
        prune in `acquire_lease` is scoped to one `task_id`, nothing would ever
        revisit it. Taking the same lock orders the two against each other, and
        `acquire_lease` re-checks that the task exists while holding it, so
        whichever runs second sees the other's outcome.
        """
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cursor,
        ):
            any_org = organization_id is ...
            await cursor.execute(
                sql.SQL(
                    'SELECT id FROM {table} WHERE slug = %s'
                    ' AND (%s OR organization_id IS NOT DISTINCT FROM %s)'
                    ' AND (%s OR id = %s)'
                    ' FOR UPDATE'
                ).format(table=self._table),
                (
                    slug,
                    any_org,
                    None if any_org else organization_id,
                    task_id is None,
                    task_id,
                ),
            )
            row = await cursor.fetchone()
            if row is None:
                return False
            task_id = row[0]
            await cursor.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))',
                (task_id,),
            )
            await cursor.execute(
                sql.SQL('DELETE FROM {leases} WHERE task_id = %s').format(
                    leases=self._leases
                ),
                (task_id,),
            )
            await cursor.execute(
                sql.SQL('DELETE FROM {table} WHERE id = %s').format(
                    table=self._table
                ),
                (task_id,),
            )
            await self._notify(conn)
        return True

    async def claim_due(
        self,
        now: datetime.datetime,
        limit: int = DEFAULT_CLAIM_LIMIT,
    ) -> list[models.Task]:
        """Claim every task due at `now` and advance its schedule.

        Claiming and advancing happen in one transaction, so the returned
        tasks are this process's alone and no other replica will fire the
        same due timestamp. Execution happens after the transaction commits;
        a slow target must never hold a row lock. A paused scheduler
        (ADR 0034) claims nothing.

        Each claim also takes a lease for :func:`claim_run_id` in the same
        transaction, which :meth:`acquire_lease` then takes over. The drain
        count of a paused scheduler reads the leases, and a claim that
        committed before the pause still fires, so it must count (SCH-5).
        """
        statement = sql.SQL(
            'SELECT {columns} FROM {table}'
            ' WHERE enabled AND next_run_at IS NOT NULL AND next_run_at <= %s'
            ' AND NOT {paused}'
            ' ORDER BY next_run_at'
            ' LIMIT %s'
            ' FOR UPDATE SKIP LOCKED'
        ).format(
            columns=self._columns(),
            table=self._table,
            paused=pauses.paused_sql(self.pause_service),
        )
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(statement, (now, limit))
            claimed = [_as_task(row) for row in await cursor.fetchall()]
            await self._advance(cursor, claimed, now)
            if not claimed:
                return claimed
            await cursor.executemany(
                sql.SQL(
                    'INSERT INTO {leases} (id, task_id, run_id, expires_at)'
                    ' VALUES (%s, %s, %s, NOW() + %s) ON CONFLICT DO NOTHING'
                ).format(leases=self._leases),
                [
                    (
                        uuid.uuid4(),
                        task.id,
                        claim_run_id(task),
                        CLAIM_LEASE_TTL,
                    )
                    for task in claimed
                ],
            )
        return claimed

    async def _advance(
        self,
        cursor: psycopg.AsyncCursor[typing.Any],
        claimed: list[models.Task],
        now: datetime.datetime,
    ) -> None:
        """Record each firing and compute the one that follows it.

        One `executemany` rather than a statement per task: the claiming
        transaction holds row locks for its whole duration, so a round trip
        per claimed task is exactly the delay this method's contract says
        not to incur.
        """
        if not claimed:
            return
        await cursor.executemany(
            sql.SQL(
                'UPDATE {table} SET last_run_at = %s, next_run_at = %s'
                ' WHERE id = %s'
            ).format(table=self._table),
            [(now, task.next_fire_time(now), task.id) for task in claimed],
        )

    async def reschedule(self, task: models.Task) -> datetime.datetime | None:
        """Recompute and store `task`'s next firing from now."""
        following = task.next_fire_time(datetime.datetime.now(datetime.UTC))
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    sql.SQL(
                        'UPDATE {table} SET next_run_at = %s WHERE id = %s'
                    ).format(table=self._table),
                    (following, task.id),
                )
            await self._notify(conn)
        return following

    async def set_enabled(
        self,
        task_id: uuid.UUID,
        *,
        enabled: bool,
        updated_by: str | None = None,
        organization_id: str | None | types.EllipsisType = ...,
    ) -> models.Task | None:
        """Enable or disable a task without deleting it.

        ``updated_by``, when given, becomes accountable for the task in the
        same statement: whoever lets a task run again answers for it.

        ``organization_id``, when given, must be the organization of the
        task when the statement runs, else nothing changes and the return
        is ``None``. Thus a task that moved to a different organization
        after the caller was authorized does not change.

        Enabling also reschedules. A task that has been disabled — by an
        operator or by the engine's skip limit — keeps the ``next_run_at`` it
        had at the time, which is in the past by the time anyone re-enables
        it. Left alone, the first tick would read that as a misfire, so
        re-enabling would be indistinguishable from never having recovered.
        """
        # A scoped copy changes only a task that it can read.
        scope, scope_params = self._scope()
        statement = sql.SQL(
            'UPDATE {table} SET enabled = %s, updated_at = %s,'
            ' updated_by = COALESCE(%s, updated_by)'
            ' WHERE id = %s'
            ' AND (%s OR organization_id IS NOT DISTINCT FROM %s)'
            ' AND {scope}'
            ' RETURNING {columns}'
        ).format(table=self._table, columns=self._columns(), scope=scope)
        now = datetime.datetime.now(datetime.UTC)
        any_org = organization_id is ...
        async with self._pool.connection() as conn, conn.transaction():
            row = await self._fetch_one(
                conn,
                statement,
                (
                    enabled,
                    now,
                    updated_by,
                    task_id,
                    any_org,
                    None if any_org else organization_id,
                    *scope_params,
                ),
            )
            if row is not None and enabled:
                following = row.next_fire_time(now)
                await conn.execute(
                    sql.SQL(
                        'UPDATE {table} SET next_run_at = %s WHERE id = %s'
                    ).format(table=self._table),
                    (following, row.id),
                )
                row = row.model_copy(update={'next_run_at': following})
            await self._notify(conn)
        return row

    async def acquire_lease(
        self,
        task_id: uuid.UUID,
        *,
        run_id: uuid.UUID,
        limit: int,
        ttl: datetime.timedelta,
    ) -> uuid.UUID | None:
        """Reserve one of `task_id`'s execution slots, if one is free.

        Returns the lease to release afterwards, or ``None`` when `limit`
        slots are already taken. The advisory lock is what makes this hold
        across replicas: ``COUNT`` cannot lock rows that do not exist yet, so
        without it two replicas both read `limit - 1` and both insert.

        `run_id` is recorded because the row is also the answer to "what is
        running right now" — :meth:`request_cancel` finds a firing by it.
        A lease that already has `run_id` (the lease of a claim) is taken
        over, and it is deleted when no slot is free.

        Expired leases are cleared here rather than by a sweeper: this is the
        only code that cares whether a slot is free, and the delete is bounded
        by the number of tasks that were running when a replica died.
        """
        lease = uuid.uuid4()
        expires_at = datetime.datetime.now(datetime.UTC) + ttl
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cursor,
        ):
            await cursor.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))',
                (task_id,),
            )
            # Checked under the lock, because `delete()` takes the same one:
            # without this a firing that reached here after a delete committed
            # would insert a lease for a task that is gone, and the prune below
            # is scoped to one `task_id`, so nothing would ever clear it.
            await cursor.execute(
                sql.SQL('SELECT 1 FROM {table} WHERE id = %s').format(
                    table=self._table
                ),
                (task_id,),
            )
            if await cursor.fetchone() is None:
                LOGGER.warning(
                    'Refusing a lease for task %s, which no longer exists',
                    task_id,
                )
                return None
            await cursor.execute(
                sql.SQL(
                    'DELETE FROM {leases}'
                    ' WHERE task_id = %s AND expires_at <= NOW()'
                ).format(leases=self._leases),
                (task_id,),
            )
            await cursor.execute(
                sql.SQL(
                    'SELECT COUNT(*) FROM {leases}'
                    ' WHERE task_id = %s AND run_id <> %s'
                ).format(leases=self._leases),
                (task_id, run_id),
            )
            row = await cursor.fetchone()
            if row is not None and row[0] >= limit:
                await cursor.execute(
                    sql.SQL('DELETE FROM {leases} WHERE run_id = %s').format(
                        leases=self._leases
                    ),
                    (run_id,),
                )
                return None
            await cursor.execute(
                sql.SQL(
                    'INSERT INTO {leases} (id, task_id, run_id, expires_at)'
                    ' VALUES (%s, %s, %s, %s) ON CONFLICT (run_id)'
                    ' DO UPDATE SET expires_at = EXCLUDED.expires_at'
                    ' RETURNING id'
                ).format(leases=self._leases),
                (lease, task_id, run_id, expires_at),
            )
            row = await cursor.fetchone()
        # The upsert returns one row: the ID of the lease it took over.
        return typing.cast('uuid.UUID', row[0]) if row else lease

    async def renew_lease(
        self, run_id: uuid.UUID, ttl: datetime.timedelta
    ) -> bool:
        """Move the expiry of the lease of `run_id` to `ttl` from now.

        Returns False when the lease is gone: it expired and another
        firing took the slot.
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(
                    'UPDATE {leases} SET expires_at = %s'
                    ' WHERE run_id = %s AND expires_at > now()'
                ).format(leases=self._leases),
                (datetime.datetime.now(datetime.UTC) + ttl, run_id),
            )
            return cursor.rowcount > 0

    async def live_run_ids(self) -> set[str]:
        """Return the run ID of each lease that has not expired."""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(
                    'SELECT run_id FROM {leases} WHERE expires_at > now()'
                ).format(leases=self._leases)
            )
            return {str(row[0]) for row in await cursor.fetchall()}

    async def release_lease(self, run_id: uuid.UUID) -> None:
        """Free the slot that the lease of `run_id` reserved."""
        async with self._pool.connection() as conn:
            await conn.execute(
                sql.SQL('DELETE FROM {leases} WHERE run_id = %s').format(
                    leases=self._leases
                ),
                (run_id,),
            )

    async def request_cancel(self, run_id: str) -> bool:
        """Ask whichever replica owns `run_id` to stop it.

        Reports whether a lease for `run_id` existed, which is the only thing
        the caller can distinguish: a run that already finished, never
        existed, or whose lease expired all look alike from here.

        Two steps because cancellation crosses processes. The flag is the
        durable record that somebody asked — it survives a listener being
        down, and it is what an operator sees. The ``NOTIFY`` is the
        enforcement: every replica listens, and the one holding this run's
        ``asyncio`` task cancels it, which interrupts the in-flight HTTP call
        instead of waiting out its timeout.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor() as cursor,
        ):
            await cursor.execute(
                sql.SQL(
                    'UPDATE {leases} SET cancel_requested = TRUE'
                    ' WHERE run_id = %s'
                ).format(leases=self._leases),
                (run_id,),
            )
            if cursor.rowcount < 1:
                return False
            # `pg_notify` rather than `NOTIFY`: the statement form takes a
            # string literal for its payload, not a bound parameter, and
            # interpolating a run_id into SQL is not worth the saving.
            await cursor.execute(
                'SELECT pg_notify(%s, %s)', (CANCEL_CHANNEL, run_id)
            )
        return True

    async def cancel_requested(self, run_id: uuid.UUID) -> bool:
        """Return whether `run_id` has been asked to stop.

        Checked once before a firing starts, which closes the window between
        taking the lease and the first HTTP call — a ``NOTIFY`` arriving in
        that window has nothing to cancel yet.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor() as cursor,
        ):
            await cursor.execute(
                sql.SQL(
                    'SELECT cancel_requested FROM {leases} WHERE run_id = %s'
                ).format(leases=self._leases),
                (run_id,),
            )
            row = await cursor.fetchone()
        return bool(row[0]) if row is not None else False

    async def record_outcome(
        self,
        task_id: uuid.UUID,
        *,
        skipped: bool = False,
        no_effect: bool = False,
    ) -> None:
        """Update the consecutive-outcome counters for a run.

        A counter resets on any other outcome, so only an unbroken streak
        trips the limits that disable a task or notify its owner.
        """
        statement = sql.SQL(
            'UPDATE {table} SET consecutive_skips = {skips},'
            ' consecutive_no_effect = {no_effect} WHERE id = %s'
        ).format(
            table=self._table,
            skips=(
                sql.SQL('consecutive_skips + 1') if skipped else sql.SQL('0')
            ),
            no_effect=(
                sql.SQL('consecutive_no_effect + 1')
                if no_effect
                else sql.SQL('0')
            ),
        )
        async with (
            self._pool.connection() as conn,
            conn.cursor() as cursor,
        ):
            await cursor.execute(statement, (task_id,))

    async def paused(self) -> bool:
        """Return ``True`` while the scheduler is paused (ADR 0034)."""
        async with self._pool.connection() as conn:
            return await pauses.paused(conn, self.pause_service)

    async def next_due_at(self) -> datetime.datetime | None:
        """Return when the soonest enabled task is due, if any.

        ``None`` while the scheduler is paused, so the loop does not wake
        for tasks that it cannot claim.
        """
        statement = sql.SQL(
            'SELECT MIN(next_run_at) AS due FROM {table}'
            ' WHERE enabled AND NOT {paused}'
        ).format(
            table=self._table, paused=pauses.paused_sql(self.pause_service)
        )
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(statement)
            row = await cursor.fetchone()
        if row is None:
            return None
        due: datetime.datetime | None = row['due']
        return due

    async def _fetch_one(
        self,
        conn: psycopg.AsyncConnection[typing.Any],
        statement: sql.SQL | sql.Composed,
        params: 'abc.Sequence[typing.Any]',
    ) -> models.Task | None:
        async with conn.cursor(row_factory=rows.dict_row) as cursor:
            await cursor.execute(statement, params)
            row = await cursor.fetchone()
        return _as_task(row) if row is not None else None

    async def _notify(self, conn: psycopg.AsyncConnection[typing.Any]) -> None:
        """Wake any listening engine so a change applies immediately."""
        await conn.execute(
            sql.SQL('NOTIFY {channel}').format(
                channel=sql.Identifier(NOTIFY_CHANNEL)
            )
        )


async def _lock_organization(
    conn: psycopg.AsyncConnection[typing.Any], organization_id: str | None
) -> None:
    """Take the shared organization lock for a task of an organization.

    A system task (no organization) takes none.
    """
    if organization_id is not None:
        await relational.lock_organization_shared(conn, organization_id)


def _as_task(row: dict[str, typing.Any]) -> models.Task:
    """Build a task from a database row."""
    return models.Task.model_validate(row)


def _as_params(task: models.Task) -> list[typing.Any]:
    """Return `task` as positional parameters in `COLUMNS` order.

    Scalars are passed as native Python objects (``uuid.UUID``,
    ``datetime``, ``list[str]``) so psycopg adapts them to the column type;
    JSON documents come from ``model_dump(mode='json')`` because they must be
    serializable all the way down.
    """
    documents = task.model_dump(mode='json')
    params: list[typing.Any] = []
    for column in COLUMNS:
        if column in _JSON_COLUMNS:
            value = documents[column]
            params.append(pg_json.Jsonb(value) if value is not None else None)
        else:
            params.append(getattr(task, column))
    return params
