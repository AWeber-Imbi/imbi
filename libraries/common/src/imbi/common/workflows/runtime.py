"""The ``workflow_runtime`` schema that imbi-api and the engine share.

imbi-api owns and applies the schema; it creates and cancels runs. The
engine executes them. Both write run events with :func:`append_event`,
so the per-run sequence is the same whoever writes.
"""

import typing
import uuid

import psycopg
from psycopg.types import json as pg_json

SCHEMA = 'workflow_runtime'

#: ``NOTIFY`` channel that wakes the engine. A hint only: it polls.
NOTIFY_CHANNEL = 'workflow_runs'

#: Run statuses that are final. A ``skipped`` run never started: it
#: repeats the dedupe key of an earlier run (ADR 0021, Dedupe).
CLOSED = ('succeeded', 'failed', 'cancelled', 'timed_out', 'skipped')

#: ``NOTIFY`` channel that wakes the trigger reconciler. A hint only: it
#: also runs on a schedule.
BINDINGS_CHANNEL = 'workflow_bindings'


async def pause_bindings(
    conn: psycopg.AsyncConnection[typing.Any], workflow_id: uuid.UUID
) -> None:
    """Disable the trigger bindings of a workflow that pauses.

    Call it in the transaction that pauses the workflow.
    """
    await conn.execute(
        'UPDATE workflows.trigger_bindings SET enabled = FALSE,'
        " sync_state = 'pending', updated_at = NOW()"
        ' WHERE workflow_id = %s',
        (workflow_id,),
    )
    await conn.execute(f'NOTIFY {BINDINGS_CHANNEL}')


#: The failed step that finished last of the run ``r``, as stored in
#: ``runs.failed_step``, or NULL when no step failed. Only an agent step
#: keeps its ``output``: the run lists read only its ``task_id``,
#: ``outcome``, ``reason``, and ``summary``.
FAILED_STEP = (
    "(SELECT jsonb_build_object('node_key', fs.node_key,"
    " 'title', fs.title, 'node_type', fs.node_type,"
    " 'attempt', fs.attempt, 'error', fs.error,"
    " 'output', CASE WHEN fs.node_type = 'agent' THEN fs.output END)"
    ' FROM workflow_runtime.step_runs AS fs'
    " WHERE fs.run_id = r.id AND fs.status = 'failed'"
    ' ORDER BY fs.finished_at DESC NULLS LAST LIMIT 1)'
)


async def store_failed_step(
    conn: psycopg.AsyncConnection[typing.Any], run_id: uuid.UUID
) -> None:
    """Copy :data:`FAILED_STEP` to the run's ``failed_step``, or ``{}``
    when no step failed, if the run is ``failed`` or ``timed_out`` and
    has none yet. Call it in the transaction that closes the run, or
    that deletes its step rows.
    """
    await conn.execute(
        'UPDATE workflow_runtime.runs AS r'  # noqa: S608
        f" SET failed_step = COALESCE({FAILED_STEP}, '{{}}')"
        " WHERE r.id = %s AND r.status IN ('failed', 'timed_out')"
        ' AND r.failed_step IS NULL',
        (run_id,),
    )


async def append_event(
    conn: psycopg.AsyncConnection[typing.Any],
    run_id: uuid.UUID,
    event_type: str,
    payload: dict[str, typing.Any],
) -> None:
    """Write the next event of a run. Call it in the run's transaction.

    The ``UPDATE`` of ``last_seq`` locks the run row, so the sequence
    has no gaps.
    """
    cur = await conn.execute(
        'UPDATE workflow_runtime.runs SET last_seq = last_seq + 1'
        ' WHERE id = %s RETURNING last_seq',
        (run_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f'No run {run_id}')
    await conn.execute(
        'INSERT INTO workflow_runtime.run_events'
        ' (run_id, seq, event_id, type, payload)'
        ' VALUES (%s, %s, %s, %s, %s)',
        (run_id, row[0], uuid.uuid4(), event_type, pg_json.Jsonb(payload)),
    )


async def append_step_event(
    conn: psycopg.AsyncConnection[typing.Any],
    run_id: typing.Any,
    node_id: str,
    event_type: str,
    **extra: typing.Any,
) -> None:
    """Write a step event that holds a snapshot of the step row.

    History rebuilds the step records from these snapshots alone
    (ADR 0021), so read the row after the change it records.
    """
    cur = await conn.execute(
        "SELECT to_jsonb(s) - ARRAY['run_id', 'state', 'call_started_at']"
        ' FROM workflow_runtime.step_runs AS s'
        ' WHERE run_id = %s AND node_id = %s',
        (run_id, node_id),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f'Run {run_id} has no step {node_id}')
    await append_event(conn, run_id, event_type, {**row[0], **extra})
