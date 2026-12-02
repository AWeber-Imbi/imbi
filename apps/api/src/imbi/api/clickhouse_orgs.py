"""Fill the organization in on ClickHouse rows written before they had it.

The ``clickhouse-org-backfill`` maintenance operation runs
:func:`backfill` after the upgrade that added ``organization_id``. A row
gets the id of the organization that owns its project now. A row whose
project is gone, or that has no project, keeps ``''``. :func:`fill` is
also what ``document-clickhouse-org-backfill`` uses.
"""

import logging
import typing

from imbi.common import clickhouse, graph

LOGGER = logging.getLogger(__name__)

#: The tables that key on ``project_id``. ``email_audit`` is not here:
#: its rows have no project.
TABLES: tuple[str, ...] = (
    'events',
    'pull_requests',
    'pull_request_reviews',
    'pull_request_review_requests',
    'score_history',
    'commits',
    'commit_drift',
    'tags',
    'maintenance_log',
)

#: Keys per mutation. ClickHouse rejects a bound parameter longer than
#: 131072 bytes, and an id array of this size is about 50 KB.
CHUNK = 2000

#: ClickHouse refuses a lightweight delete on these tables, so their
#: deletes are mutations.
_NO_LIGHTWEIGHT_DELETE = frozenset({'score_latest_org_data'})


async def delete_rows(
    table: str, where: str, params: dict[str, typing.Any]
) -> int:
    """Delete the rows of ``imbi.<table>`` that match ``where``; return
    the count.

    A lightweight delete (it marks the rows, and merges remove them)
    where ClickHouse allows one. It waits for every replica. A table
    with no matching rows gets no delete, so a re-run costs only the
    count.
    """
    rows = await clickhouse.query(
        f'SELECT count() AS c FROM imbi.{table} WHERE {where}',  # noqa: S608
        params,
    )
    count = int(rows[0]['c']) if rows else 0
    if count:
        statement = (
            f'ALTER TABLE imbi.{table} DELETE'
            if table in _NO_LIGHTWEIGHT_DELETE
            else f'DELETE FROM imbi.{table}'  # noqa: S608
        )
        await clickhouse.command(
            f'{statement} WHERE {where} SETTINGS mutations_sync = 2,'
            ' lightweight_deletes_sync = 2',
            params,
        )
    return count


_PROJECTS: typing.LiteralString = (
    'MATCH (p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o:Organization)'
    ' WHERE o.id IS NOT NULL RETURN p.id AS project_id, o.id AS org_id'
)

#: Rebuilds the state of each project in ``score_latest_org_data`` from
#: ``score_history``. The same statement is the
#: ``score_latest_org_data_populate`` step of the schemata. It runs
#: again here after ``score_history`` is filled in, because a mutation
#: does not go through the materialized view. Every state is ``argMax``
#: or ``max``, so a row that the view or an earlier run wrote does not
#: change the result.
SCORE_LATEST_POPULATE = (
    'INSERT INTO imbi.score_latest_org_data'
    ' SELECT project_id, argMaxState(score, timestamp),'
    ' maxState(timestamp),'
    ' argMaxState(organization_id, (timestamp, organization_id))'
    ' FROM imbi.score_history GROUP BY project_id'
)

#: A workflow email is the only email to an organization, and every
#: workflow email written after the upgrade has its organization. So a
#: workflow row without one is from before the upgrade, and its
#: organization cannot be found. A welcome or password reset email is
#: to a user and keeps ``''`` before and after the upgrade, so those
#: rows are not deleted.
_EMAIL_COUNT = (
    'SELECT count() AS c FROM imbi.email_audit'
    " WHERE organization_id = '' AND template_name = 'workflow'"
)
_EMAIL_DELETE = (
    'ALTER TABLE imbi.email_audit DELETE'
    " WHERE organization_id = '' AND template_name = 'workflow'"
    ' SETTINGS mutations_sync = 2'
)

_WHERE = "{column} = '' AND has({{keys:Array(String)}}, {key})"
_COUNT = 'SELECT count() AS c FROM imbi.{table} WHERE {where}'
_FILL = (
    'ALTER TABLE imbi.{table} UPDATE {column} = transform('
    "{key}, {{keys:Array(String)}}, {{values:Array(String)}}, '')"
    ' WHERE ' + _WHERE + ' SETTINGS mutations_sync = 2'
)


_ORG_SLUG_IDS: typing.LiteralString = (
    'MATCH (o:Organization) WHERE o.id IS NOT NULL'
    ' RETURN o.slug AS slug, o.id AS id'
)


async def org_slug_ids(db: graph.Graph) -> list[tuple[str, str]]:
    """Return ``(slug, id)`` of each organization that has an id."""
    records = await db.execute(_ORG_SLUG_IDS, {}, ['slug', 'id'])
    return [
        (str(graph.parse_agtype(r['slug'])), str(graph.parse_agtype(r['id'])))
        for r in records
    ]


async def fill(
    table: str, column: str, key: str, pairs: list[tuple[str, str]]
) -> int:
    """Set ``column`` from ``key`` by the ``(key, value)`` pairs on the
    rows where it is ``''``; return the count of rows changed.

    Two parallel arrays, not a Map: the driver sends a dict parameter
    as JSON, which ClickHouse cannot parse as a Map. ``mutations_sync =
    2`` waits until every replica has the change, so the next chunk and
    the next run see it. Only rows with no value match, so a re-run
    changes nothing that an earlier run filled in.
    """
    names = {'table': table, 'column': column, 'key': key}
    count = _COUNT.format(table=table, where=_WHERE.format(**names))
    changed = 0
    for start in range(0, len(pairs), CHUNK):
        chunk = pairs[start : start + CHUNK]
        params = {
            'keys': [k for k, _ in chunk],
            'values': [v for _, v in chunk],
        }
        rows = await clickhouse.query(count, params)
        missing = int(rows[0]['c']) if rows else 0
        if missing:
            await clickhouse.command(_FILL.format(**names), params)
        changed += missing
    return changed


async def backfill(db: graph.Graph) -> int:
    """Fill ``organization_id`` in on the project rows that have none,
    rebuild ``score_latest_org_data``, and delete the workflow email
    rows that have none; return the count of rows changed."""
    records = await db.execute(_PROJECTS, {}, ['project_id', 'org_id'])
    pairs = [
        (
            str(graph.parse_agtype(r['project_id'])),
            str(graph.parse_agtype(r['org_id'])),
        )
        for r in records
    ]
    changed = 0
    for table in TABLES:
        changed += await fill(table, 'organization_id', 'project_id', pairs)
    await clickhouse.command(SCORE_LATEST_POPULATE)
    rows = await clickhouse.query(_EMAIL_COUNT)
    deleted = int(rows[0]['c']) if rows else 0
    if deleted:
        await clickhouse.command(_EMAIL_DELETE)
    changed += deleted
    if changed:
        LOGGER.info(
            'Filled organization_id in on or deleted %d ClickHouse rows',
            changed,
        )
    return changed
