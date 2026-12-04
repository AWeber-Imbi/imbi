"""The engine's reads and writes of ``workflow_runtime`` (ADR 0021).

A claim takes one claimable run with ``FOR UPDATE SKIP LOCKED`` and
writes a lease in the same transaction, as the scheduler does. Every
later write of the claim checks the lease first, so a worker whose
lease expired and was taken over writes nothing.
"""

import contextlib
import datetime
import typing
import uuid
from collections import abc

import psycopg
import psycopg_pool
from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.common import pauses
from imbi.common.workflows import history, runtime
from imbi.common.workflows.registry import http

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]

#: The runs that a worker can claim, whatever their ``due_at``. A queued
#: run starts when no run with its concurrency key is running and no
#: older run with the key is queued, so runs with one key start in
#: creation order. A run with a cancel request is always claimable, so
#: that it can close. While the engine is paused (ADR 0034), queued
#: runs do not start; running runs continue to their end.
_CLAIMABLE = (
    "\n WHERE r.status IN ('queued', 'running')"  # noqa: S608 -- constants
    """
   AND (%(org)s::text IS NULL OR r.organization_id = %(org)s)
   AND (r.status = 'running' OR r.cancel_requested OR NOT """
    + pauses.PAUSED
    + """)
   AND NOT EXISTS (SELECT 1 FROM workflow_runtime.leases AS l
                    WHERE l.run_id = r.id AND l.expires_at > NOW())
   AND (r.status = 'running' OR r.cancel_requested
        OR r.concurrency_key IS NULL
        OR NOT EXISTS (
          SELECT 1 FROM workflow_runtime.runs AS o
           WHERE o.workflow_id = r.workflow_id
             AND o.concurrency_key = r.concurrency_key
             AND o.id <> r.id
             AND (o.status = 'running'
                  OR (o.status = 'queued'
                      AND (o.created_at, o.id) < (r.created_at, r.id)))))
"""
)

# Both queries are built from module constants only.
_CLAIM = (
    'SELECT r.* FROM workflow_runtime.runs AS r'  # noqa: S608
    + _CLAIMABLE
    + """   AND r.due_at <= NOW()
 ORDER BY r.due_at
 LIMIT 1
   FOR UPDATE OF r SKIP LOCKED
"""
)

#: The earliest due time of a claimable run. A run that is leased or
#: blocked by its concurrency key does not wake idle workers.
_NEXT_DUE = (
    'SELECT MIN(r.due_at) FROM workflow_runtime.runs AS r'  # noqa: S608
    + _CLAIMABLE
)


class LeaseLost(Exception):
    """Another worker holds the run now. Drop the claim."""


class Store:
    def __init__(
        self, pool: Pool, worker_id: str, organization_id: str | None = None
    ) -> None:
        self.pool = pool
        self.worker_id = worker_id
        #: Claim only the runs of this organization. ``None``, as in
        #: production, claims every run. Tests that share one database
        #: with other engines set it.
        self.organization_id = organization_id
        #: The ``platform.service_pauses`` row that pauses this engine.
        #: Tests set a name of their own, so that a pause does not stop
        #: the engines of other tests.
        self.pause_service = 'workflows'

    def _params(self) -> dict[str, str | None]:
        return {'org': self.organization_id, 'pause': self.pause_service}

    async def claim(self, ttl: datetime.timedelta) -> Row | None:
        """Claim the claimable run that is due first."""
        async with (
            self.pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(_CLAIM, self._params())
            run = await cur.fetchone()
            if run is None:
                return None
            # The lease check of _CLAIM uses the snapshot of the
            # statement, and the row lock does not make Postgres check
            # it again: a claim that committed after that snapshot can
            # hold a live lease now. Take only an expired lease.
            await cur.execute(
                'INSERT INTO workflow_runtime.leases AS l'
                ' (run_id, worker_id, expires_at) VALUES (%s, %s, %s)'
                ' ON CONFLICT (run_id) DO UPDATE SET'
                ' worker_id = EXCLUDED.worker_id,'
                ' expires_at = EXCLUDED.expires_at'
                ' WHERE l.expires_at <= NOW() RETURNING 1',
                (
                    run['id'],
                    self.worker_id,
                    datetime.datetime.now(datetime.UTC) + ttl,
                ),
            )
            return run if await cur.fetchone() else None

    async def release(
        self,
        run_id: uuid.UUID,
        due_at: datetime.datetime | None,
        claimed_due_at: datetime.datetime,
    ) -> None:
        """Drop the lease. ``due_at`` is when the run is claimable next.

        ``due_at`` changes only when this worker still held the lease:
        a run that another worker took over keeps its schedule. When the
        run's due time is no longer ``claimed_due_at``, the due time
        that the claim read, something woke the run during the tick (a
        cancel request), and the earlier of the two times stays.
        """
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                'DELETE FROM workflow_runtime.leases'
                ' WHERE run_id = %s AND worker_id = %s RETURNING 1',
                (run_id, self.worker_id),
            )
            if due_at is not None and await cur.fetchone() is not None:
                await conn.execute(
                    'UPDATE workflow_runtime.runs SET due_at ='
                    ' CASE WHEN due_at = %(claimed)s THEN %(new)s'
                    ' ELSE LEAST(due_at, %(new)s) END WHERE id = %(id)s',
                    {'claimed': claimed_due_at, 'new': due_at, 'id': run_id},
                )

    async def load(self, run: Row) -> tuple[dict[str, Row], Row]:
        """Return the step rows by node id, and the pinned version with
        the workflow's slug and owner team."""
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(
                'SELECT * FROM workflow_runtime.step_runs WHERE run_id = %s',
                (run['id'],),
            )
            steps = {s['node_id']: s for s in await cur.fetchall()}
            await cur.execute(
                'SELECT v.graph, v.settings, w.slug, w.name,'
                ' w.owner_team_id FROM workflows.workflow_versions AS v'
                ' JOIN workflows.workflows AS w ON w.id = v.workflow_id'
                ' WHERE v.workflow_id = %s AND v.version = %s',
                (run['workflow_id'], run['version']),
            )
            version = await cur.fetchone()
        if version is None:
            raise LookupError(
                f'Workflow {run["workflow_id"]} has no version '
                f'{run["version"]}'
            )
        return steps, version

    async def run_status(
        self, organization_id: str, run_id: uuid.UUID
    ) -> str | None:
        """Return the status of a run of the organization, or ``None``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status FROM workflow_runtime.runs'
                ' WHERE id = %s AND organization_id = %s',
                (run_id, organization_id),
            )
            row = await cur.fetchone()
            return str(row[0]) if row else None

    async def grantable_bindings(
        self, organization_id: str, references: abc.Iterable[str]
    ) -> set[str]:
        """Return the references of ``references`` whose binding in the
        organization is ``grantable``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                http.GRANTABLE_BINDINGS_QUERY,
                (organization_id, sorted(references)),
            )
            return {str(row[0]) for row in await cur.fetchall()}

    async def next_due(self) -> datetime.datetime | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(_NEXT_DUE, self._params())
            row = await cur.fetchone()
            return row[0] if row else None

    @contextlib.asynccontextmanager
    async def write(self, run_id: uuid.UUID) -> abc.AsyncGenerator[Conn]:
        """Open a transaction that holds the run's lease.

        After the commit, the events that the transaction wrote go to
        ClickHouse (ADR 0021, Run history).

        Raises:
            LeaseLost: This worker does not hold the lease any more.

        """
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                'SELECT r.last_seq FROM workflow_runtime.leases AS l'
                ' JOIN workflow_runtime.runs AS r ON r.id = l.run_id'
                ' WHERE l.run_id = %s AND l.worker_id = %s FOR UPDATE OF l',
                (run_id, self.worker_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise LeaseLost(str(run_id))
            yield conn
        await history.publish_since(self.pool, run_id, row[0])


async def update(
    conn: Conn, table: str, where: dict[str, typing.Any], **values: typing.Any
) -> None:
    """``UPDATE workflow_runtime.<table>``. Dicts are written as JSON."""
    await conn.execute(
        sql.SQL('UPDATE {table} SET {values} WHERE {where}').format(
            table=sql.Identifier(runtime.SCHEMA, table),
            values=sql.SQL(', ').join(
                sql.SQL('{} = %s').format(sql.Identifier(k)) for k in values
            ),
            where=sql.SQL(' AND ').join(
                sql.SQL('{} = %s').format(sql.Identifier(k)) for k in where
            ),
        ),
        [_value(v) for v in (*values.values(), *where.values())],
    )


def _value(value: typing.Any) -> typing.Any:
    return pg_json.Jsonb(value) if isinstance(value, dict) else value
