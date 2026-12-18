"""Postgres repository for workflow runs (ADR 0021).

imbi-api creates and cancels runs here; imbi-workflows executes them.
A change to a run and its event commit in one transaction.
"""

import contextlib
import dataclasses
import datetime
import json
import typing
import uuid
from collections import abc

import fastapi
import psycopg
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api.workflows import store
from imbi.common.auth import permissions
from imbi.common.workflows import history, runtime, walk

#: The origin kind of a run that a ``run_workflow`` step of another run
#: started. Its origin id is the id of that run.
CHILD_KIND = 'workflow'

#: The lineage limit counts the runs of a lineage made in this window
#: before now (:func:`lineage_runs`): a rate limit, so a long-lived
#: ticket keeps working while a loop of workflows that start each
#: other stops.
LINEAGE_WINDOW = datetime.timedelta(hours=1)

#: A side effect with no response for this long is stale: its call has
#: stopped (ADR 0021, unknown-outcome reconciliation).
STALE_AFTER = '15 minutes'

#: A failed run is not archived for this long after it closed, so an
#: operator can retry its failed agent step (ADR 0021, retry a failed
#: agent step).
FAILED_RUN_HOLD = datetime.timedelta(days=7)

#: An open run that no engine works on: its lease expired and no worker
#: took it again, or it is overdue by 5 minutes when nothing (no other
#: run of its concurrency key) holds it back. A closed run can keep a
#: stale lease row: it is not stuck. ``r`` is the run, ``l`` its lease.
_STUCK = (
    "((l.expires_at < NOW() AND r.status IN ('queued', 'running'))"
    " OR (r.due_at < NOW() - INTERVAL '5 minutes'"
    "     AND (r.status = 'running'"
    "          OR (r.status = 'queued' AND r.concurrency_key IS NULL))))"
)

#: The runs of an organization made in the last ``days`` days, and its
#: stuck runs of any age. Takes the organization id and ``days``.
_ORG_RUNS_WHERE = (
    'WHERE r.organization_id = %s'
    ' AND (r.created_at > NOW() - make_interval(days => %s)'
    f' OR {_STUCK})'
)
_ORG_RUNS = (
    'FROM workflow_runtime.runs AS r'
    ' JOIN workflows.workflows AS w ON w.id = r.workflow_id'
    ' LEFT JOIN workflow_runtime.leases AS l ON l.run_id = r.id'
    f' {_ORG_RUNS_WHERE}'
)
_FAILED = "r.status IN ('failed', 'timed_out')"
#: Appended to :data:`_ORG_RUNS_WHERE`: the runs of one workflow, by
#: organization and slug. An id, so ``runs_workflow_created_idx`` applies.
_ONE_WORKFLOW = (
    ' AND r.workflow_id = (SELECT id FROM workflows.workflows'
    ' WHERE organization_id = %s AND slug = %s)'
)

#: The principal of the engine: the slug of its service account
#: (``auth/internal_services.py``).
ENGINE_PRINCIPAL = permissions.WORKFLOWS_ACCOUNT

#: The stale side effects of runs of an organization. A key is
#: ``[principal, action, caller key]`` (:func:`side_effect_key`), and the
#: engine's caller key is ``<run_id>:<node_key>`` for a step, or
#: ``<run_id>/failure-notice`` or ``<run_id>/ticket-failure-notice``.
#: Only keys of the engine principal are listed: a key of another
#: caller (a person who deploys with an ``Idempotency-Key``) is not a
#: workflow call, also when it starts with a run ID.
#: ``retryable``: the step failed the run with ``outcome_unknown``, the
#: run is not archived, has no cancel request, and its deadline has not
#: passed. The deadline counts from the run's start, as in the engine,
#: and a retry starts it again. Only the step that failed the run can
#: run again: its failure took no wired edge. A step whose ``Failed``
#: edge the run took is not retryable, because a retry would reset only
#: that step
#: and the step that failed the run would close it again. An operator
#: can still clear such a key, or mark it done, with no retry.
#: ``step-assign-ticket`` is not retryable: a person may have moved the
#: ticket after the first call, and a second hand-off would take it back.
_STALE = """
WITH e AS (
  SELECT key, created_at,
         CASE WHEN key LIKE '[%%' THEN key::jsonb ->> 1 END AS action,
         CASE WHEN key LIKE '[%%' THEN key::jsonb ->> 2 END AS caller_key
    FROM workflow_runtime.side_effects
   WHERE response IS NULL AND created_at < NOW() - %(stale)s::interval
     AND CASE WHEN key LIKE '[%%' THEN key::jsonb ->> 0 END = %(principal)s
)
SELECT e.key, e.action, e.created_at, r.id AS run_id,
       r.status AS run_status, r.error AS run_error,
       w.slug AS workflow_slug, w.name AS workflow_name,
       CASE WHEN substr(e.caller_key, 37, 1) = ':'
            THEN substr(e.caller_key, 38) END AS node_key,
       s.node_id, s.node_type, s.input AS step_input,
       COALESCE(e.action IN ('deployment', 'step-email', 'step-slack')
         AND r.status = 'failed' AND r.error = 'outcome_unknown'
         AND r.log_archived_at IS NULL AND NOT r.cancel_requested
         AND s.status = 'failed' AND s.error = 'outcome_unknown'
         AND NOT EXISTS (
           SELECT 1 FROM jsonb_array_elements(v.graph -> 'edges') AS ed
            WHERE ed ->> 'source' = s.node_id
              AND (ed ->> 'port')::int = s.port)
         AND COALESCE(r.started_at, r.created_at)
             + make_interval(secs => COALESCE(
               (v.settings ->> 'max_run_time_seconds')::int, 7200))
             > NOW(), FALSE) AS retryable
  FROM e
  JOIN workflow_runtime.runs AS r ON r.id::text = left(e.caller_key, 36)
  JOIN workflows.workflows AS w ON w.id = r.workflow_id
  JOIN workflows.workflow_versions AS v
    ON v.workflow_id = r.workflow_id AND v.version = r.version
  LEFT JOIN workflow_runtime.step_runs AS s
    ON s.run_id = r.id AND substr(e.caller_key, 37, 1) = ':'
   AND s.node_key = substr(e.caller_key, 38)
 WHERE r.organization_id = %(org)s
   AND (%(key)s::text IS NULL OR e.key = %(key)s)
 ORDER BY e.created_at
"""


def side_effect_key(principal: str, action: str, idempotency_key: str) -> str:
    """Return the ``side_effects`` key. JSON, so no part can run into
    the next one."""
    return json.dumps([principal, action, idempotency_key])


class _ChangedError(Exception):
    """The run or the step changed: roll the transaction back."""


class NotActive(LookupError):
    """The workflow of a new run is gone or not active."""


@dataclasses.dataclass(frozen=True)
class NewRun:
    organization_id: str
    workflow_id: uuid.UUID
    version: int
    trigger_node_id: str
    origin_kind: str
    origin_id: str
    #: The origin record: the user, the scheduler task id, or the
    #: webhook id and the delivery id.
    origin: dict[str, typing.Any]
    idempotency_key: str | None
    payload: dict[str, typing.Any]
    concurrency_key: str | None
    activated_by: str
    #: The workflow's dedupe key filled with the payload. Stored on the
    #: run, so a later run can match it.
    dedupe_key: str | None = None
    #: How far back a run with the same dedupe key makes this one a
    #: duplicate. ``None``: no limit.
    dedupe_window_seconds: int | None = None
    #: Skip the run when it is a duplicate. A person's run is not.
    skip_duplicate: bool = False
    #: The project of a webhook run, also in ``origin``. A duplicate
    #: must be a run of the same project or a run with no project.
    #: ``None``: any run counts.
    project_id: str | None = None


class RunStore:
    def __init__(self, pool: store.Pool) -> None:
        self._pool = pool

    async def _all(
        self, query: str, params: tuple[typing.Any, ...]
    ) -> list[store.Row]:
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(query, params)  # pyright: ignore[reportArgumentType]
            return await cur.fetchall()

    async def create(
        self, run: NewRun, max_lineage_runs: int | None = None
    ) -> tuple[store.Row, bool]:
        """Write a queued run. Return it, and ``False`` for a repeat.

        With ``max_lineage_runs``, the lineage of ``run`` is counted
        under its lock in the transaction of the write
        (:func:`check_lineage`).

        A repeat of an idempotency key for the same workflow returns
        the first run.

        A duplicate (:func:`_duplicate_of`) is written ``skipped`` and
        closed, with ``duplicate_of``, when ``run.skip_duplicate`` is
        set. The engine never claims it.

        The workflow row is locked ``FOR SHARE`` first, so a delete,
        which locks it ``FOR UPDATE``, cannot pass between its open-run
        check and its ``DELETE`` while a run is written.

        Raises:
            LineageLimitReached: The lineage of ``run`` holds
                ``max_lineage_runs`` runs.
            NotActive: The workflow is gone or not active.

        """
        async with self._pool.connection() as conn, conn.transaction():
            if max_lineage_runs is not None:
                await check_lineage(
                    conn,
                    run.organization_id,
                    run.origin['lineage'],
                    max_lineage_runs,
                )
            created, new = await self._write(conn, run)
        if new:
            await history.publish_since(self._pool, created['id'], 0)
        return created, new

    async def _write(
        self, conn: psycopg.AsyncConnection[typing.Any], run: NewRun
    ) -> tuple[store.Row, bool]:
        """Write ``run`` in the transaction of ``conn``, as :meth:`create`
        does, and publish nothing."""
        async with conn.cursor(row_factory=rows.dict_row) as cur:
            await cur.execute(
                'SELECT status FROM workflows.workflows WHERE id = %s'
                ' FOR SHARE',
                (run.workflow_id,),
            )
            workflow = await cur.fetchone()
            if workflow is None or workflow['status'] != 'active':
                raise NotActive(str(run.workflow_id))
            duplicate_of = (
                await _duplicate_of(cur, run)
                if run.skip_duplicate and run.dedupe_key is not None
                else None
            )
            status = 'queued' if duplicate_of is None else 'skipped'
            await cur.execute(
                'INSERT INTO workflow_runtime.runs (id, organization_id,'
                ' workflow_id, version, trigger_node_id, origin_kind,'
                ' origin_id, origin, idempotency_key, payload,'
                ' concurrency_key, activated_by, dedupe_key, duplicate_of,'
                ' status, closed_at) VALUES'
                ' (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                ' %s, CASE WHEN %s THEN NOW() END)'
                # A repeat hits runs_workflow_idempotency_key.
                ' ON CONFLICT DO NOTHING RETURNING *',
                (
                    uuid.uuid4(),
                    run.organization_id,
                    run.workflow_id,
                    run.version,
                    run.trigger_node_id,
                    run.origin_kind,
                    run.origin_id,
                    pg_json.Jsonb(run.origin),
                    run.idempotency_key,
                    pg_json.Jsonb(run.payload),
                    run.concurrency_key,
                    run.activated_by,
                    run.dedupe_key,
                    duplicate_of,
                    status,
                    duplicate_of is not None,
                ),
            )
            created = await cur.fetchone()
            if created is None:
                await cur.execute(
                    'SELECT * FROM workflow_runtime.runs'
                    ' WHERE organization_id = %s AND workflow_id = %s'
                    ' AND origin_kind = %s AND origin_id = %s'
                    ' AND idempotency_key = %s',
                    (
                        run.organization_id,
                        run.workflow_id,
                        run.origin_kind,
                        run.origin_id,
                        run.idempotency_key,
                    ),
                )
                return typing.cast(store.Row, await cur.fetchone()), False
            await runtime.append_event(
                conn,
                created['id'],
                'run.created',
                {'origin_kind': run.origin_kind, 'origin_id': run.origin_id},
            )
            if duplicate_of is None:
                await conn.execute(f'NOTIFY {runtime.NOTIFY_CHANNEL}')
            else:
                await runtime.append_event(
                    conn,
                    created['id'],
                    'run.skipped',
                    {'duplicate_of': str(duplicate_of)},
                )
        return created, True

    async def child_run(
        self, organization_id: str, parent_run_id: uuid.UUID, key: str
    ) -> store.Row | None:
        """Return the run that the ``run_workflow`` step of
        ``parent_run_id`` with the idempotency key ``key`` started.

        Waits for a :meth:`start_child` of the key that is writing.
        """
        async with self.key_lock(organization_id, key) as conn:
            return await _child_run(conn, organization_id, parent_run_id, key)

    async def start_child(
        self, run: NewRun, max_lineage_runs: int
    ) -> tuple[store.Row, bool]:
        """Write the child run of a ``run_workflow`` step.
        Return it, and ``False`` when the key has a child run already.

        The key's child run is returned even when it is of another
        workflow. The lookup, the lineage count, and the write use the
        one connection that holds :meth:`key_lock` and a lock on the
        lineage until the write commits.

        Raises:
            LineageLimitReached: The lineage of ``run`` holds
                ``max_lineage_runs`` runs.
            NotActive: The workflow is gone or not active.

        """
        parent_run_id = uuid.UUID(run.origin_id)
        key = typing.cast(str, run.idempotency_key)
        async with self.key_lock(run.organization_id, key) as conn:
            found = await _child_run(
                conn, run.organization_id, parent_run_id, key
            )
            if found is not None:
                return found, False
            lineage = run.origin['lineage']
            # Child runs of one lineage have different keys: lock the
            # lineage too, so two of them cannot both pass the count.
            await check_lineage(
                conn, run.organization_id, lineage, max_lineage_runs
            )
            created, new = await self._write(conn, run)
        if new:
            await history.publish_since(self._pool, created['id'], 0)
        return created, new

    async def cancel_child(
        self, organization_id: str, parent_run_id: uuid.UUID, key: str
    ) -> None:
        """Ask the engine to stop the open child run of a ``run_workflow``
        step, once a :meth:`start_child` of the key that is writing has
        committed."""
        async with self.key_lock(organization_id, key) as conn:
            found = await _child_run(conn, organization_id, parent_run_id, key)
            if found is not None:
                await _cancel(conn, found['id'])

    @contextlib.asynccontextmanager
    async def key_lock(
        self, organization_id: str, key: str
    ) -> abc.AsyncGenerator[psycopg.AsyncConnection[typing.Any]]:
        """Hold a transaction-scoped advisory lock on ``key`` until exit,
        and yield the connection of its transaction.

        Callers with the same key run one after the other, so a write
        that commits inside the block is seen by the next caller. Do the
        work of the block on the yielded connection: a second connection
        of the pool, taken while the lock holds one, can wait for a
        connection that a caller waiting for the lock holds.
        """
        async with self._pool.connection() as conn, conn.transaction():
            await _xact_lock(conn, 'workflow-run-key', organization_id, key)
            yield conn

    @contextlib.asynccontextmanager
    async def lineage_lock(
        self, organization_id: str, lineage: str
    ) -> abc.AsyncGenerator[psycopg.AsyncConnection[typing.Any]]:
        """Hold the lock on ``lineage`` that :meth:`start_child` takes
        until exit, as :meth:`key_lock` does for a key."""
        async with self._pool.connection() as conn, conn.transaction():
            await _xact_lock(
                conn, 'workflow-lineage', organization_id, lineage
            )
            yield conn

    async def list_runs(
        self, workflow_id: uuid.UUID, limit: int
    ) -> list[store.Row]:
        """Return the runs of a workflow, newest first."""
        return await self._all(
            'SELECT * FROM workflow_runtime.runs WHERE workflow_id = %s'
            ' ORDER BY created_at DESC, id LIMIT %s',
            (workflow_id, limit),
        )

    async def get(
        self, workflow_id: uuid.UUID, run_id: uuid.UUID
    ) -> store.Row | None:
        found = await self._all(
            'SELECT * FROM workflow_runtime.runs'
            ' WHERE workflow_id = %s AND id = %s',
            (workflow_id, run_id),
        )
        return found[0] if found else None

    async def steps(self, run_id: uuid.UUID) -> list[store.Row]:
        return await self._all(
            'SELECT * FROM workflow_runtime.step_runs WHERE run_id = %s'
            ' ORDER BY started_at NULLS LAST, node_id',
            (run_id,),
        )

    async def cancel(self, run_id: uuid.UUID) -> bool:
        """Ask the engine to stop a run. ``False`` when it is closed."""
        async with self._pool.connection() as conn, conn.transaction():
            return await _cancel(conn, run_id)

    async def attention(self, organization_id: str) -> list[store.Row]:
        """Return the runs that an admin should look at, newest first.

        ``failed``: a run failed or timed out in the last 7 days.
        ``stuck``: an open run that no engine works on: its lease expired
        and no worker took it again, or it is overdue by 5 minutes when
        nothing (no other run of its concurrency key) holds it back.
        """
        return await self._all(
            'SELECT r.*, w.slug AS workflow_slug, w.name AS workflow_name,'  # noqa: S608
            ' l.worker_id, l.expires_at AS lease_expires_at,'
            " CASE WHEN r.status IN ('failed', 'timed_out')"
            " THEN 'failed' ELSE 'stuck' END AS reason"
            ' FROM workflow_runtime.runs AS r'
            ' JOIN workflows.workflows AS w ON w.id = r.workflow_id'
            ' LEFT JOIN workflow_runtime.leases AS l ON l.run_id = r.id'
            ' WHERE r.organization_id = %s AND ('
            "  (r.status IN ('failed', 'timed_out')"
            "   AND r.closed_at > NOW() - INTERVAL '7 days')"
            f' OR {_STUCK})'
            ' ORDER BY COALESCE(r.closed_at, r.created_at) DESC LIMIT 100',
            (organization_id,),
        )

    async def org_runs(
        self,
        organization_id: str,
        days: int,
        limit: int,
        workflow: str | None = None,
    ) -> list[store.Row]:
        """Return the runs of an organization made in the last ``days``
        days, and its stuck runs of any age, newest first. ``workflow``
        is a workflow slug: only the runs of that workflow.

        ``stuck`` is as in :meth:`attention`. ``limit`` applies only to
        the runs that are not stuck, so an old stuck run is always in
        the result.
        """
        return await self._all(
            'SELECT * FROM ('  # noqa: S608
            'SELECT r.*, w.slug AS workflow_slug, w.name AS workflow_name,'
            f' COALESCE({_STUCK}, FALSE) AS stuck,'
            f' ROW_NUMBER() OVER (PARTITION BY COALESCE({_STUCK}, FALSE)'
            ' ORDER BY r.created_at DESC, r.id) AS n'
            f' {_ORG_RUNS}{_ONE_WORKFLOW if workflow else ""}'
            ') AS x WHERE x.stuck OR x.n <= %s'
            ' ORDER BY x.created_at DESC, x.id',
            (
                organization_id,
                days,
                *((organization_id, workflow) if workflow else ()),
                limit,
            ),
        )

    async def org_run_counts(
        self,
        organization_id: str,
        days: int,
        workflow: str | None = None,
        *,
        by_run: bool = False,
    ) -> list[store.Row]:
        """Count the runs of :meth:`org_runs`, with no limit, by workflow,
        origin kind, status, and ``stuck``.

        A failed or timed-out run is also counted by its run error and
        by the failed step that finished last (``failed_step``): its
        ``title``, ``step_error``, and the ``reason`` and ``outcome`` of
        an agent step. A run closed before ``failed_step`` existed has
        none: its step is read from the step rows, as in
        :meth:`failed_steps`. An archived one has no step rows. It is a
        row of its own with its id in ``archived_id``.

        With ``by_run``, each run is a row of its own with its ``id``,
        ``origin_id``, and the ``task_id`` of an agent step, for a
        search.
        """
        # ponytail: by_run reads one row per run in the window; filter
        # in SQL if a search of a 90-day window gets slow.
        # ponytail: the step-row and archive fallbacks serve only runs
        # closed before failed_step; they go out of every window 90
        # days after the release that added it, so drop them then.
        return await self._all(
            'SELECT w.slug AS workflow_slug, w.name AS workflow_name,'  # noqa: S608
            f' r.origin_kind, r.status, COALESCE({_STUCK}, FALSE) AS stuck,'
            f' CASE WHEN {_FAILED} THEN r.error END AS error,'
            f' CASE WHEN {_FAILED} AND r.log_archived_at IS NOT NULL'
            ' AND r.failed_step IS NULL THEN r.id END AS archived_id,'
            " s.f->>'title' AS title, s.f->>'error' AS step_error,"
            " s.f->'output'->>'reason' AS reason,"
            " s.f->'output'->>'outcome' AS outcome,"
            + (
                " r.id, r.origin_id, s.f->'output'->>'task_id' AS task_id,"
                if by_run
                else ''
            )
            + ' COUNT(*) AS count, MAX(r.created_at) AS last'
            ' FROM workflow_runtime.runs AS r'
            ' JOIN workflows.workflows AS w ON w.id = r.workflow_id'
            ' LEFT JOIN workflow_runtime.leases AS l ON l.run_id = r.id'
            f' LEFT JOIN LATERAL (SELECT CASE WHEN {_FAILED}'
            f' THEN COALESCE(r.failed_step, {runtime.FAILED_STEP})'
            ' END AS f) AS s ON TRUE'
            f' {_ORG_RUNS_WHERE}{_ONE_WORKFLOW if workflow else ""}'
            ' GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11'
            + (', 12, 13, 14' if by_run else ''),
            (
                organization_id,
                days,
                *((organization_id, workflow) if workflow else ()),
            ),
        )

    async def failed_steps(
        self, run_ids: list[uuid.UUID]
    ) -> dict[str, store.Row]:
        """Return the failed step that finished last, by run id.

        Only a run whose log is not archived has step rows.
        """
        found = await self._all(
            'SELECT DISTINCT ON (run_id) * FROM workflow_runtime.step_runs'
            " WHERE run_id = ANY(%s) AND status = 'failed'"
            ' ORDER BY run_id, finished_at DESC NULLS LAST',
            (run_ids,),
        )
        return {str(row['run_id']): row for row in found}

    # --- Archive sweep (ADR 0021, Run history) ---------------------------

    async def unarchived(
        self, after: tuple[str, uuid.UUID] | None, limit: int
    ) -> list[store.Row]:
        """Return a page of the runs whose log is not archived.

        The page is ordered by organization and id, and starts after the
        ``(organization_id, id)`` that ended the page before.
        """
        return await self._all(
            'SELECT * FROM workflow_runtime.runs'
            ' WHERE log_archived_at IS NULL'
            ' AND (organization_id, id) > (%s, %s)'
            ' ORDER BY organization_id, id LIMIT %s',
            (*(after or ('', uuid.UUID(int=0))), limit),
        )

    async def orphan_agent_tasks(self) -> list[store.Row]:
        """Return the agent tasks whose agent step has ended, and that
        have open agent work: the task or a descendant that the task
        owns is open and has no cancel.

        An agent step writes its run id and node key in the origin of
        its task (ADR 0021). A task is an orphan when its run is closed
        or gone, or its step is not ``running``, or it is the task of an
        earlier attempt of the step: an operator retry gives the step a
        new task key, so a task whose cancel failed before the retry is
        still found. The engine cancels the task when the step ends, but
        only as best effort.

        The walk goes up from each open agent ticket without a cancel,
        through the tickets of the same run, and stops before a ticket
        of another run: the boundary of
        :meth:`tickets.TicketStore.cancel_tree`. Each step task on the
        walk is a candidate. Thus a task that closed or got a cancel
        while its children were open is still found, also when a child
        is the task of a running step of the same run.

        A ticket that a person reopened, or handed off to the other
        assignee kind, is not the step's work (ADR 0028). It is not a
        candidate, and the walk does not go above it, also when it is
        not a step task: the cancel walk of the reconcile stops at it
        too. Such a ticket has ``period_started_at``: no other write
        sets it, and archiving does not clear it.
        """
        return await self._all(
            'WITH RECURSIVE up (organization_id, id, parent_id, run_id,'
            ' stop) AS ('
            ' SELECT organization_id, id, parent_id,'
            " origin->>'workflow_run_id', period_started_at IS NOT NULL"
            " FROM tickets.tickets WHERE status <> 'closed'"
            " AND control <> 'cancel' AND assignee_kind <> 'person'"
            ' UNION SELECT p.organization_id, p.id, p.parent_id,'
            " COALESCE(up.run_id, p.origin->>'workflow_run_id'),"
            ' p.period_started_at IS NOT NULL'
            ' FROM tickets.tickets AS p JOIN up'
            ' ON p.organization_id = up.organization_id'
            ' AND p.id = up.parent_id'
            ' WHERE NOT up.stop'
            " AND (up.run_id IS NULL OR p.origin->>'workflow_run_id'"
            " IS NULL OR p.origin->>'workflow_run_id' = up.run_id))"
            ' SELECT t.id, t.organization_id, t.short_id, t.origin,'
            ' t.period_started_at FROM tickets.tickets AS t'
            ' LEFT JOIN workflow_runtime.runs AS r'
            " ON r.id::text = t.origin->>'workflow_run_id'"
            ' AND r.organization_id = t.organization_id'
            ' LEFT JOIN workflow_runtime.step_runs AS s'
            " ON s.run_id = r.id AND s.node_key = t.origin->>'node_key'"
            ' WHERE t.id IN (SELECT id FROM up)'
            " AND t.origin ? 'workflow_run_id'"
            ' AND (r.id IS NULL OR r.status = ANY(%s)'
            " OR s.status IS DISTINCT FROM 'running'"
            " OR t.idempotency_key IS DISTINCT FROM s.run_id::text || ':'"
            ' || s.node_key || CASE WHEN s.task_attempt > 0'
            " THEN ':r' || s.task_attempt ELSE '' END)"
            ' AND t.period_started_at IS NULL',
            (list(runtime.CLOSED),),
        )

    async def orphan_child_runs(self) -> list[store.Row]:
        """Return the open runs whose waiting ``run_workflow`` step ended.

        A child run is an orphan when its parent run is closed, or the
        step that started it reached a terminal status, or it is the
        child run of an earlier attempt of the step: an operator retry
        gives the step a new key. Only a step that waits (``wait`` is
        not ``false`` in its input) has orphans. :meth:`archive` keeps
        the step rows of a parent while a child run that it waits on is
        open, so a parent whose step rows are gone has no orphans. A
        child run that waits for a cancel already is left out.
        """
        return await self._all(
            'SELECT c.id FROM workflow_runtime.runs AS c'
            ' JOIN workflow_runtime.runs AS p'
            ' ON p.id = c.origin_id::uuid'
            ' AND p.organization_id = c.organization_id'
            ' JOIN workflow_runtime.step_runs AS s'
            " ON s.run_id = p.id AND s.node_id = c.origin->>'parent_node_id'"
            " WHERE c.origin_kind = 'workflow' AND NOT c.cancel_requested"
            ' AND NOT (c.status = ANY(%s))'
            " AND s.input->'wait' IS DISTINCT FROM 'false'::jsonb"
            ' AND (p.status = ANY(%s) OR s.status = ANY(%s)'
            " OR c.idempotency_key IS DISTINCT FROM s.run_id::text || ':'"
            ' || s.node_key || CASE WHEN s.task_attempt > 0'
            " THEN ':r' || s.task_attempt ELSE '' END)",
            (
                list(runtime.CLOSED),
                list(runtime.CLOSED),
                list(walk.TERMINAL),
            ),
        )

    async def orphan_swarm_runs(self) -> list[store.Row]:
        """Return the open swarm runs whose ``run_swarm`` step ended.

        As :meth:`orphan_child_runs`: the parent run is closed, the step
        reached a terminal status, or the swarm run is of an earlier
        attempt of the step (its ``origin.key`` is not the key of the
        step now). The step row is optional: the archive of a closed
        parent run deletes it.
        """
        return await self._all(
            'SELECT r.* FROM swarms.runs AS r'
            ' JOIN workflow_runtime.runs AS p'
            " ON p.id = (r.origin->>'parent_run_id')::uuid"
            ' AND p.organization_id = r.organization_id'
            ' LEFT JOIN workflow_runtime.step_runs AS s'
            " ON s.run_id = p.id AND s.node_id = r.origin->>'parent_node_id'"
            " WHERE r.state IN ('selecting', 'running', 'paused')"
            ' AND (p.status = ANY(%s) OR (s.run_id IS NOT NULL'
            ' AND (s.status = ANY(%s)'
            " OR r.origin->>'key' IS DISTINCT FROM s.run_id::text || ':'"
            ' || s.node_key || CASE WHEN s.task_attempt > 0'
            " THEN ':r' || s.task_attempt ELSE '' END)))",
            (list(runtime.CLOSED), list(walk.TERMINAL)),
        )

    async def events_with_seqs(
        self, run_id: uuid.UUID, seqs: list[int]
    ) -> list[store.Row]:
        """Return the events of a run with the given seqs, by seq."""
        return await self._all(
            'SELECT * FROM workflow_runtime.run_events'
            ' WHERE run_id = %s AND seq = ANY(%s) ORDER BY seq',
            (run_id, seqs),
        )

    async def archive(self, run_id: uuid.UUID, last_seq: int) -> bool:
        """Delete the events and step rows of a closed run, and set
        ``log_archived_at``. The ``runs`` row stays.

        Do this only after ClickHouse has every seq up to ``last_seq``
        and the terminal summary row. Return ``False`` and change nothing
        when the run is open, is archived, has events after
        ``last_seq``, failed less than :data:`FAILED_RUN_HOLD` ago,
        failed with ``outcome_unknown`` and has a side effect with no
        response, or has an open child run that a ``run_workflow`` step
        waits on. The step row of that child run must stay until the
        child run closes, so the sweep can still cancel it
        (:meth:`orphan_child_runs`).
        """
        async with self._pool.connection() as conn, conn.transaction():
            # A run that an unknown outcome failed keeps its step rows
            # while the key has no response, so an operator can resolve
            # it and retry the step. Other runs skip the key scan.
            cur = await conn.execute(
                'UPDATE workflow_runtime.runs SET log_archived_at = NOW()'
                ' WHERE id = %s AND status = ANY(%s)'
                ' AND log_archived_at IS NULL AND last_seq = %s'
                " AND NOT (status = 'failed'"
                ' AND closed_at > NOW() - %s)'
                " AND (error IS DISTINCT FROM 'outcome_unknown'"
                ' OR NOT EXISTS (SELECT 1 FROM workflow_runtime.side_effects'
                " WHERE response IS NULL AND CASE WHEN key LIKE '[%%'"
                ' THEN key::jsonb ->> 0 = %s'
                ' AND left(key::jsonb ->> 2, 36) = %s END))'
                ' AND NOT EXISTS (SELECT 1 FROM workflow_runtime.runs AS c'
                ' JOIN workflow_runtime.step_runs AS s ON s.run_id = %s'
                " AND s.node_id = c.origin->>'parent_node_id'"
                " WHERE c.origin_kind = 'workflow'"
                ' AND c.organization_id = runs.organization_id'
                ' AND c.origin_id = %s AND NOT (c.status = ANY(%s))'
                " AND s.input->'wait' IS DISTINCT FROM 'false'::jsonb)",
                (
                    run_id,
                    list(runtime.CLOSED),
                    last_seq,
                    FAILED_RUN_HOLD,
                    ENGINE_PRINCIPAL,
                    str(run_id),
                    run_id,
                    str(run_id),
                    list(runtime.CLOSED),
                ),
            )
            if not cur.rowcount:
                return False
            # A run closed before failed_step existed: keep its failed
            # step on the run, so the run lists need not read ClickHouse.
            await runtime.store_failed_step(conn, run_id)
            await conn.execute(
                'DELETE FROM workflow_runtime.run_events WHERE run_id = %s',
                (run_id,),
            )
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs WHERE run_id = %s',
                (run_id,),
            )
        return True

    async def recorded(
        self, principal: str, action: str, idempotency_key: str
    ) -> dict[str, typing.Any] | None:
        """Return the result that :meth:`once` stored for the key, or
        ``None`` when no call with the key started.

        Raises:
            fastapi.HTTPException: ``409 outcome_unknown``: a call with
                the key started and did not finish.

        """
        found = await self._all(
            'SELECT response FROM workflow_runtime.side_effects'
            ' WHERE key = %s',
            (side_effect_key(principal, action, idempotency_key),),
        )
        if not found:
            return None
        if found[0]['response'] is None:
            raise _outcome_unknown()
        return typing.cast(dict[str, typing.Any], found[0]['response'])

    async def once(
        self,
        principal: str,
        action: str,
        idempotency_key: str,
        call: abc.Callable[[], abc.Awaitable[dict[str, typing.Any]]],
    ) -> dict[str, typing.Any]:
        """Run ``call`` once per key. A repeat returns the first result.

        The stored key is the principal, the action, and the caller's
        key together (:func:`side_effect_key`), so the same caller key
        on two routes, or from two principals, never meets.

        A refusal (``4xx``) acts before the side effect, so the key is
        released and a repeat may try again. Any other failure can come
        after it: the key stays.

        Raises:
            fastapi.HTTPException: ``409 outcome_unknown``: a call with
                the key started and did not finish, so it may or may
                not have acted.

        """
        key = side_effect_key(principal, action, idempotency_key)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                'INSERT INTO workflow_runtime.side_effects (key)'
                ' VALUES (%s) ON CONFLICT (key) DO NOTHING',
                (key,),
            )
            repeat = not cur.rowcount
        if repeat:
            found = await self._all(
                'SELECT response FROM workflow_runtime.side_effects'
                ' WHERE key = %s',
                (key,),
            )
            # No row: the first call was refused and released the key
            # after this INSERT saw it. Its outcome is still unknown here.
            if not found or found[0]['response'] is None:
                raise _outcome_unknown()
            return typing.cast(dict[str, typing.Any], found[0]['response'])
        try:
            response = await call()
        except fastapi.HTTPException as e:
            if e.status_code < 500:
                await self.release(principal, action, idempotency_key)
            raise
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.side_effects SET response = %s'
                ' WHERE key = %s',
                (pg_json.Jsonb(response), key),
            )
        return response

    # --- Unknown outcomes (ADR 0021, unknown-outcome reconciliation) ----

    async def release(
        self, principal: str, action: str, idempotency_key: str
    ) -> None:
        """Release a key of :meth:`once` whose call did not act, so that
        a repeat may try again."""
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.side_effects WHERE key = %s',
                (side_effect_key(principal, action, idempotency_key),),
            )

    async def stale_side_effects(
        self, organization_id: str, key: str | None = None
    ) -> list[store.Row]:
        """Return the stale side effects of the organization's runs.

        ``key`` returns that one side effect only, if it is stale.
        """
        return await self._all(
            _STALE,
            typing.cast(
                typing.Any,
                {
                    'stale': STALE_AFTER,
                    'org': organization_id,
                    'key': key,
                    'principal': ENGINE_PRINCIPAL,
                },
            ),
        )

    async def resolve_side_effect(
        self,
        key: str,
        response: dict[str, typing.Any] | None,
        retry: tuple[uuid.UUID, str] | None,
    ) -> bool:
        """Resolve a side effect with no response. Never automatic.

        ``response`` is stored as its result, so a repeat of the key gets
        it and does not act; ``None`` deletes the key, so a repeat acts
        again. ``retry`` is a run id and a node id: the run opens again
        and the step runs again, from the start. The steps that the
        failure cancelled are ``pending`` again.

        Return ``False`` and change nothing when the key has a response
        or is gone, or the run or the step changed.
        """
        try:
            async with self._pool.connection() as conn, conn.transaction():
                if response is None:
                    cur = await conn.execute(
                        'DELETE FROM workflow_runtime.side_effects'
                        ' WHERE key = %s AND response IS NULL',
                        (key,),
                    )
                else:
                    cur = await conn.execute(
                        'UPDATE workflow_runtime.side_effects'
                        ' SET response = %s'
                        ' WHERE key = %s AND response IS NULL',
                        (pg_json.Jsonb(response), key),
                    )
                if not cur.rowcount:
                    return False
                if retry is None:
                    return True
                seq = await _reopen(conn, *retry)
        except _ChangedError:
            return False
        await history.publish_since(self._pool, retry[0], seq)
        return True

    async def retry_agent_step(
        self,
        run_id: uuid.UUID,
        node_id: str,
        note: str | None,
        by: str | None,
    ) -> bool:
        """Open a failed run again and run its failed agent step again,
        with a new task (ADR 0021, retry a failed agent step).

        ``note`` goes in the description of the new task, and ``by``,
        the person who wrote it, owns the task.

        Return ``False`` and change nothing when the run or the step
        cannot retry (see :func:`_reopen`).
        """
        state = {'retry_note': note, 'retry_by': by} if note else {}
        try:
            async with self._pool.connection() as conn, conn.transaction():
                seq = await _reopen(conn, run_id, node_id, state)
        except _ChangedError:
            return False
        await history.publish_since(self._pool, run_id, seq)
        return True


async def _xact_lock(
    conn: psycopg.AsyncConnection[typing.Any], *parts: str
) -> None:
    """Take a transaction-scoped advisory lock on ``parts``."""
    await conn.execute(
        'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
        (json.dumps(list(parts)),),
    )


class LineageLimitReached(Exception):
    """The lineage of a new run made the most runs it can in the last
    :data:`LINEAGE_WINDOW`."""


async def check_lineage(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    lineage: str,
    max_lineage_runs: int,
) -> None:
    """Raise :class:`LineageLimitReached` when ``lineage`` made
    ``max_lineage_runs`` runs in the last :data:`LINEAGE_WINDOW`. The
    count holds the lock of :meth:`RunStore.lineage_lock` until the
    transaction of ``conn`` ends: write the new run in it, so that two
    writers cannot both pass the count."""
    await _xact_lock(conn, 'workflow-lineage', organization_id, lineage)
    if await lineage_runs(conn, organization_id, lineage) >= max_lineage_runs:
        raise LineageLimitReached(lineage)


async def lineage_runs(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    lineage: str,
) -> int:
    """Return how many ``ticket_state_changed``,
    ``ticket_fields_changed``, ``ticket_labels_changed``, and
    ``workflow`` runs, and swarm runs, have ``lineage`` in their origin
    and were made in the last :data:`LINEAGE_WINDOW`
    (:mod:`imbi.api.workflows.ticket_trigger`). A ticket run whose
    origin has ``by_person`` does not count: a person's change started
    it, not a workflow. No ``ticket_commented`` run counts: only a
    person's comment starts one, also before ``by_person``."""
    cur = await conn.execute(
        'SELECT count(*) FROM workflow_runtime.runs'
        # A literal kind per branch, so the planner uses the partial
        # index of each kind, which ends in created_at; by_person
        # filters the rows it finds.
        " WHERE origin_kind = 'ticket_state_changed'"
        " AND organization_id = %s AND origin->>'lineage' = %s"
        ' AND created_at > NOW() - %s'
        " AND origin->>'by_person' IS NULL"
        ' UNION ALL'
        ' SELECT count(*) FROM workflow_runtime.runs'
        " WHERE origin_kind = 'ticket_fields_changed'"
        " AND organization_id = %s AND origin->>'lineage' = %s"
        ' AND created_at > NOW() - %s'
        " AND origin->>'by_person' IS NULL"
        ' UNION ALL'
        ' SELECT count(*) FROM workflow_runtime.runs'
        " WHERE origin_kind = 'ticket_labels_changed'"
        " AND organization_id = %s AND origin->>'lineage' = %s"
        ' AND created_at > NOW() - %s'
        " AND origin->>'by_person' IS NULL"
        ' UNION ALL'
        ' SELECT count(*) FROM workflow_runtime.runs'
        " WHERE origin_kind = 'workflow'"
        " AND organization_id = %s AND origin->>'lineage' = %s"
        ' AND created_at > NOW() - %s'
        ' UNION ALL'
        # The swarm runs of run_swarm steps.
        ' SELECT count(*) FROM swarms.runs'
        ' WHERE origin IS NOT NULL AND organization_id = %s'
        " AND origin->>'lineage' = %s AND created_at > NOW() - %s",
        (organization_id, lineage, LINEAGE_WINDOW) * 5,
    )
    return sum(int(row[0]) for row in await cur.fetchall())


async def _child_run(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    parent_run_id: uuid.UUID,
    key: str,
) -> store.Row | None:
    """Return the run of ``parent_run_id`` with the idempotency key
    ``key`` (:meth:`RunStore.child_run`)."""
    async with conn.cursor(row_factory=rows.dict_row) as cur:
        await cur.execute(
            'SELECT * FROM workflow_runtime.runs'
            " WHERE origin_kind = 'workflow' AND organization_id = %s"
            ' AND origin_id = %s AND idempotency_key = %s',
            (organization_id, str(parent_run_id), key),
        )
        return await cur.fetchone()


async def _cancel(
    conn: psycopg.AsyncConnection[typing.Any], run_id: uuid.UUID
) -> bool:
    """Ask the engine to stop a run (:meth:`RunStore.cancel`).

    ``due_at`` is set to now, also when it is earlier, so an engine
    tick that holds the run sees the wake when it releases the run.
    """
    cur = await conn.execute(
        'UPDATE workflow_runtime.runs SET cancel_requested = TRUE,'
        ' due_at = NOW()'
        ' WHERE id = %s AND NOT (status = ANY(%s))',
        (run_id, list(runtime.CLOSED)),
    )
    if not cur.rowcount:
        return False
    await conn.execute(f'NOTIFY {runtime.NOTIFY_CHANNEL}')
    return True


async def _duplicate_of(
    cur: psycopg.AsyncCursor[store.Row], run: NewRun
) -> uuid.UUID | None:
    """Return the newest run that makes ``run`` a duplicate, if any.

    That is a run of the workflow with the same dedupe key, made within
    the window, that did the work or still can: ``queued``,
    ``running``, ``succeeded``, or ``cancelled`` after it started. A
    person stopped a cancelled run on purpose, so a repeat does not
    start it again. A ``failed`` or ``timed_out`` run did not finish
    the work, so the next repeat retries it. A ``skipped`` run, or one
    cancelled before it started, did nothing, so it does not count.

    When ``run`` has a project, only a run of that project or a run
    with no project counts: one delivery that starts runs for several
    projects dedupes each project on its own, and a person's run counts
    for every project. A run with no project matches on workflow and
    key.

    Takes a transaction lock on the key first, so two runs with one key
    serialize: under READ COMMITTED the second sees the first after the
    first commits.
    """
    await cur.execute(
        'SELECT pg_advisory_xact_lock(hashtext(%s))',
        (f'dedupe:{run.workflow_id}:{run.dedupe_key}',),
    )
    await cur.execute(
        'SELECT id FROM workflow_runtime.runs'
        ' WHERE workflow_id = %s AND dedupe_key = %s'
        " AND (status IN ('queued', 'running', 'succeeded')"
        "      OR (status = 'cancelled' AND started_at IS NOT NULL))"
        ' AND (%s::bigint IS NULL'
        '      OR created_at > NOW() - make_interval(secs => %s))'
        " AND (%s::text IS NULL OR origin->>'project_id' IS NULL"
        "      OR origin->>'project_id' = %s)"
        ' ORDER BY created_at DESC LIMIT 1',
        (
            run.workflow_id,
            run.dedupe_key,
            run.dedupe_window_seconds,
            run.dedupe_window_seconds,
            run.project_id,
            run.project_id,
        ),
    )
    found = await cur.fetchone()
    return None if found is None else found['id']


async def _reopen(
    conn: typing.Any,
    run_id: uuid.UUID,
    node_id: str,
    agent_retry: dict[str, typing.Any] | None = None,
) -> int:
    """Open a failed run again and run the step that failed it again.

    The step failed with ``outcome_unknown``, or, with ``agent_retry``,
    it is an agent step. An agent step gets the next ``task_attempt``,
    so it makes a new task, and ``agent_retry`` is its state: the note
    of the operator for the description of that task. The max run time
    counts again from now.

    The steps that the failure cancelled are ``pending`` again. A
    ``run_workflow`` step among them gets the next ``task_attempt`` and
    loses the child run in its state, so it starts a new child run
    with a new key instead of the one that the failure cancelled. A
    ``run_swarm`` step gets the next ``task_attempt`` too, so it starts
    a new swarm run.

    Return the run's ``last_seq`` before the change.

    Raises:
        _ChangedError: The workflow is gone, the run is not failed, is
            archived, has a cancel request, has a running run of its
            concurrency key, or the step did not fail the run that way.
            A step whose ``Failed`` edge the run took did not fail the
            run.

    """
    # Lock the workflow row as RunStore.create does, so that a delete,
    # which locks it FOR UPDATE, does not pass its open-run check while
    # the run opens.
    cur = await conn.execute(
        'SELECT 1 FROM workflows.workflows AS w'
        ' JOIN workflow_runtime.runs AS r ON r.workflow_id = w.id'
        ' WHERE r.id = %s FOR SHARE OF w',
        (run_id,),
    )
    if await cur.fetchone() is None:
        raise _ChangedError
    # Serialize the transitions to ``running`` of one concurrency key:
    # reopens, and the engine's start of a queued run, which takes the
    # same lock. Under READ COMMITTED two of them can both pass the NOT
    # EXISTS check below. A separate statement gives the UPDATE a
    # snapshot after the lock.
    await conn.execute(
        'SELECT pg_advisory_xact_lock(hashtext(r.workflow_id::text'
        " || ':' || r.concurrency_key)) FROM workflow_runtime.runs AS r"
        ' WHERE r.id = %s AND r.concurrency_key IS NOT NULL',
        (run_id,),
    )
    cur = await conn.execute(
        "UPDATE workflow_runtime.runs AS r SET status = 'running',"
        ' error = NULL, failed_step = NULL, closed_at = NULL,'
        ' due_at = NOW(), started_at = NOW()'
        " WHERE r.id = %s AND r.status = 'failed'"
        ' AND r.log_archived_at IS NULL AND NOT r.cancel_requested'
        # The engine claims a running run before it checks the
        # concurrency key, so do not open a run beside a running one.
        ' AND NOT EXISTS (SELECT 1 FROM workflow_runtime.runs AS o'
        ' WHERE o.workflow_id = r.workflow_id'
        ' AND o.concurrency_key = r.concurrency_key'
        " AND o.status = 'running') RETURNING r.last_seq",
        (run_id,),
    )
    seq = await cur.fetchone()
    step = await conn.execute(
        "UPDATE workflow_runtime.step_runs AS s SET status = 'running',"
        ' error = NULL, port = NULL, state = %(state)s,'
        ' call_started_at = NULL, finished_at = NULL, started_at = NOW(),'
        ' used_seconds = 0,'
        # An agent retry is a new task: its retries and output start over.
        ' attempt = CASE WHEN %(agent)s THEN 1 ELSE s.attempt END,'
        ' output = CASE WHEN %(agent)s THEN NULL ELSE s.output END,'
        ' task_attempt = s.task_attempt + %(agent)s::int'
        ' WHERE s.run_id = %(run)s AND s.node_id = %(node)s'
        " AND s.status = 'failed' AND CASE WHEN %(agent)s"
        " THEN s.node_type = 'agent' ELSE s.error = 'outcome_unknown' END"
        # A step that took its Failed edge did not fail the run.
        ' AND NOT EXISTS (SELECT 1 FROM workflow_runtime.runs AS r'
        ' JOIN workflows.workflow_versions AS v'
        ' ON v.workflow_id = r.workflow_id AND v.version = r.version'
        " CROSS JOIN jsonb_array_elements(v.graph -> 'edges') AS ed"
        " WHERE r.id = s.run_id AND ed ->> 'source' = s.node_id"
        " AND (ed ->> 'port')::int = s.port)",
        {
            'state': pg_json.Jsonb(agent_retry or {}),
            'agent': agent_retry is not None,
            'run': run_id,
            'node': node_id,
        },
    )
    if seq is None or not step.rowcount:
        raise _ChangedError
    reopened = await conn.execute(
        "UPDATE workflow_runtime.step_runs SET status = 'pending',"
        ' finished_at = NULL,'
        ' task_attempt = task_attempt'
        " + (node_type IN ('run_workflow', 'run_swarm'))::int,"
        " state = CASE WHEN node_type = 'run_workflow'"
        " THEN state - 'run_id' - 'workflow' ELSE state END"
        " WHERE run_id = %s AND status = 'cancelled' RETURNING node_id",
        (run_id,),
    )
    await runtime.append_event(
        conn, run_id, 'run.retried', {'node_id': node_id}
    )
    await runtime.append_step_event(
        conn,
        run_id,
        node_id,
        'step.started',
        retry_of='outcome_unknown' if agent_retry is None else 'operator',
    )
    for (pending,) in await reopened.fetchall():
        await runtime.append_step_event(conn, run_id, pending, 'step.pending')
    await conn.execute(f'NOTIFY {runtime.NOTIFY_CHANNEL}')
    return int(seq[0])


def _outcome_unknown() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409,
        detail={
            'error': 'outcome_unknown',
            'message': 'A call with this idempotency key started and did '
            'not finish',
        },
    )
