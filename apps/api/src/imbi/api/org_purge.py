"""Purge the analytics data of deleted organizations.

An organization delete removes the graph and relational rows at once
and records the delete in ``organizations.deleted``. The ClickHouse
rows of the organization stay for ``IMBI_ORGANIZATION_PURGE_GRACE_DAYS``.
Then the ``org-purge`` maintenance operation deletes them and sets
``purged_at``.

The purge finds rows by organization ID only, so a new organization
with the slug of a deleted one keeps its rows. It does not find a row
with no organization ID (written before the column, or with no
organization), or a table with no organization column
(``document_versions``, the release components, ``scheduler_runs``).
"""

import typing

import psycopg

from imbi.common import clickhouse, graph

#: Each table with rows of one organization, and its organization column.
TABLES: tuple[tuple[str, str], ...] = (
    ('events', 'organization_id'),
    ('operations_log', 'organization_id'),
    ('pull_requests', 'organization_id'),
    ('pull_request_reviews', 'organization_id'),
    ('pull_request_review_requests', 'organization_id'),
    ('score_history', 'organization_id'),
    ('commits', 'organization_id'),
    ('commit_drift', 'organization_id'),
    ('tags', 'organization_id'),
    ('maintenance_log', 'organization_id'),
    ('email_audit', 'organization_id'),
    ('ticket_events', 'organization_id'),
    ('agent_usage', 'organization_id'),
    ('workflow_run_events', 'organization_id'),
    ('workflow_runs', 'organization_id'),
    ('secret_audit_events', 'organization_id'),
    ('document_read_events', 'org_id'),
    ('document_read_sessions', 'org_id'),
)

#: Project IDs per delete. ClickHouse rejects a bound parameter longer
#: than 131072 bytes (as ``clickhouse_orgs.CHUNK``).
CHUNK = 2000

#: The lock of the reads and writes of ``organizations.deleted`` here.
#: Two purges of one organization do the same deletes, so the lock only
#: gives this module a connection.
_LOCK_KEY = 'organization-purge'

_DUE: typing.LiteralString = (
    'SELECT organization_id FROM organizations.deleted'
    ' WHERE purged_at IS NULL'
    " AND deleted_at <= NOW() - %s * INTERVAL '1 day'"
    ' ORDER BY deleted_at'
)
_MARK_PURGED: typing.LiteralString = (
    'UPDATE organizations.deleted SET purged_at = NOW()'
    ' WHERE organization_id = %s AND purged_at IS NULL'
)


async def due(db: graph.Graph, grace_days: int) -> list[str]:
    """Return the IDs of the organizations deleted ``grace_days`` or
    more days ago and not purged yet, oldest delete first."""

    async def run(
        _execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> list[str]:
        cursor = await conn.execute(_DUE, (grace_days,))
        return [str(row[0]) for row in await cursor.fetchall()]

    return await db.locked_with_connection(_LOCK_KEY, run)


async def mark_purged(db: graph.Graph, org_id: str) -> None:
    """Set ``purged_at``, so that the next run skips the organization."""

    async def run(
        _execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> None:
        await conn.execute(_MARK_PURGED, (org_id,))

    await db.locked_with_connection(_LOCK_KEY, run)


async def purge(org_id: str) -> int:
    """Delete the ClickHouse rows of the organization; return the count.

    Each delete is lightweight (it marks the rows, and merges remove
    them) and waits for every replica. A table with no rows of the
    organization gets no delete, so a second run costs only the counts.
    If a delete fails, the deletes before it stay done, and the next
    run continues.
    """
    deleted = await _purge_score_latest(org_id)
    params = {'org_id': org_id}
    for table, column in TABLES:
        where = f'{column} = {{org_id:String}}'
        rows = await clickhouse.query(
            f'SELECT count() AS c FROM imbi.{table} WHERE {where}',  # noqa: S608
            params,
        )
        count = int(rows[0]['c']) if rows else 0
        if count:
            await clickhouse.command(
                f'DELETE FROM imbi.{table} WHERE {where}'  # noqa: S608
                ' SETTINGS mutations_sync = 2',
                params,
            )
        deleted += count
    return deleted


async def _purge_score_latest(org_id: str) -> int:
    """Delete the latest score of each project whose latest score row
    is of the organization.

    ``score_latest_org_data`` holds aggregate states by project, so its
    rows are found through the ``score_latest`` view. A project whose
    latest row is of another organization keeps its state. ClickHouse
    refuses a lightweight delete on this table, so this is a mutation
    (one row per project, so a small table).
    """
    rows = await clickhouse.query(
        'SELECT project_id FROM imbi.score_latest'
        ' WHERE organization_id = {org_id:String}',
        {'org_id': org_id},
    )
    ids = [str(row['project_id']) for row in rows]
    for start in range(0, len(ids), CHUNK):
        await clickhouse.command(
            'ALTER TABLE imbi.score_latest_org_data DELETE'
            ' WHERE has({ids:Array(String)}, project_id)'
            ' SETTINGS mutations_sync = 2',
            {'ids': ids[start : start + CHUNK]},
        )
    return len(ids)
