"""Fill ``organization_id`` in on the project-keyed ClickHouse rows.

The ``clickhouse-org-backfill`` maintenance operation runs
:func:`backfill` after the upgrade that added the column. A row gets
the id of the organization that owns its project now. A row whose
project is gone, or that has no project, keeps ``''``.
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

#: Projects per mutation. ClickHouse rejects a bound parameter longer
#: than 131072 bytes, and an id array of this size is about 50 KB.
CHUNK = 2000

_PROJECTS: typing.LiteralString = (
    'MATCH (p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o:Organization)'
    ' WHERE o.id IS NOT NULL RETURN p.id AS project_id, o.id AS org_id'
)
# Two parallel arrays, not a Map: the driver sends a dict parameter as
# JSON, which ClickHouse cannot parse as a Map. ``mutations_sync = 2``
# waits until every replica has the change, so the next chunk and the
# next run see it. The WHERE matches only rows with no organization, so
# a re-run changes nothing that an earlier run filled in.
_MISSING = (
    "SELECT count() AS c FROM imbi.{table} WHERE organization_id = ''"
    ' AND has({{ids:Array(String)}}, project_id)'
)
_FILL = (
    'ALTER TABLE imbi.{table} UPDATE organization_id = transform('
    "project_id, {{ids:Array(String)}}, {{orgs:Array(String)}}, '')"
    " WHERE organization_id = '' AND has({{ids:Array(String)}}, project_id)"
    ' SETTINGS mutations_sync = 2'
)


async def backfill(db: graph.Graph) -> int:
    """Fill ``organization_id`` in on the rows that have none; return
    the count of rows changed."""
    records = await db.execute(_PROJECTS, {}, ['project_id', 'org_id'])
    pairs = [
        (
            str(graph.parse_agtype(r['project_id'])),
            str(graph.parse_agtype(r['org_id'])),
        )
        for r in records
    ]
    changed = 0
    for start in range(0, len(pairs), CHUNK):
        chunk = pairs[start : start + CHUNK]
        params = {
            'ids': [project_id for project_id, _ in chunk],
            'orgs': [org_id for _, org_id in chunk],
        }
        for table in TABLES:
            rows = await clickhouse.query(_MISSING.format(table=table), params)
            missing = int(rows[0]['c']) if rows else 0
            if missing:
                await clickhouse.command(_FILL.format(table=table), params)
            changed += missing
    if changed:
        LOGGER.info('Filled organization_id in on %d ClickHouse rows', changed)
    return changed
