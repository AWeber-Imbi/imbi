"""Purge the ClickHouse rows of deleted projects and documents.

A project or document delete removes only the graph nodes. Its
ClickHouse rows stay. The ``orphan-purge`` maintenance operation finds
the project and document IDs that ClickHouse has and the graph does
not, and records each one in ``organizations.orphans`` when it first
finds it. When an ID was found ``IMBI_ORGANIZATION_PURGE_GRACE_DAYS``
or more days ago, and the graph still does not have it, the operation
deletes its rows. So the grace period starts at the first run after the
delete, not at the delete. It also reaches the rows that the
organization purge cannot: rows with no organization ID, and rows of
projects deleted before this operation existed.

A row with an empty ``project_id`` or ``document_id`` is not an orphan.
The ticket, agent usage, and secret audit rows have a ``project_id``
but belong to a ticket or an organization, so they stay.
"""

import typing

from imbi.api import clickhouse_orgs
from imbi.common import clickhouse, graph


class Kind(typing.NamedTuple):
    name: str
    #: Every ID of the graph nodes of this kind.
    live: typing.LiteralString
    #: The IDs in ``{ids}`` that a graph node of this kind has.
    still_live: typing.LiteralString
    column: str
    tables: tuple[str, ...]


KINDS: tuple[Kind, ...] = (
    Kind(
        'project',
        'MATCH (n:Project) RETURN n.id AS id',
        'MATCH (n:Project) WHERE n.id IN {ids} RETURN n.id AS id',
        'project_id',
        (
            'events',
            'operations_log',
            'pull_requests',
            'pull_request_reviews',
            'pull_request_review_requests',
            'score_history',
            'score_latest_org_data',
            'commits',
            'commit_drift',
            'tags',
            'maintenance_log',
            'release_components',
            'release_component_batches',
        ),
    ),
    Kind(
        'document',
        'MATCH (n:Document) RETURN n.id AS id',
        'MATCH (n:Document) WHERE n.id IN {ids} RETURN n.id AS id',
        'document_id',
        (
            'document_versions',
            'document_read_events',
            'document_read_sessions',
        ),
    ),
)

#: ClickHouse refuses a lightweight delete on these tables.
_MUTATE = frozenset({'score_latest_org_data'})

_RECORD: typing.LiteralString = (
    'INSERT INTO organizations.orphans (kind, item_id)'
    ' SELECT %s, unnest(%s::text[]) ON CONFLICT DO NOTHING'
)
_DUE: typing.LiteralString = (
    'SELECT item_id FROM organizations.orphans'
    ' WHERE kind = %s AND item_id = ANY(%s)'
    " AND found_at <= NOW() - %s * INTERVAL '1 day'"
)


async def purge(db: graph.Graph, grace_days: int) -> int:
    """Record the orphans, delete the rows of the due ones, and return
    the count of rows deleted."""
    deleted = 0
    for kind in KINDS:
        deleted += await _purge_kind(db, kind, grace_days)
    return deleted


async def _purge_kind(db: graph.Graph, kind: Kind, grace_days: int) -> int:
    # ClickHouse first, then the graph: a node made after the ClickHouse
    # read has no ID in it, so it cannot show as an orphan.
    found: set[str] = set()
    for table in kind.tables:
        rows = await clickhouse.query(
            f'SELECT DISTINCT {kind.column} AS id FROM imbi.{table}'  # noqa: S608
            f" WHERE {kind.column} != ''",
        )
        found.update(str(row['id']) for row in rows)
    if not found:
        return 0
    live = await db.execute(kind.live, {}, ['id'])
    found -= {str(graph.parse_agtype(row['id'])) for row in live}
    if not found:
        return 0
    async with db.pool.connection() as conn:
        await conn.execute(_RECORD, (kind.name, sorted(found)))
        cursor = await conn.execute(
            _DUE, (kind.name, sorted(found), grace_days)
        )
        due = {str(row[0]) for row in await cursor.fetchall()}
    deleted = 0
    chunk = clickhouse_orgs.CHUNK
    ids = sorted(due)
    for start in range(0, len(ids), chunk):
        deleted += await _delete(db, kind, ids[start : start + chunk])
    return deleted


async def _delete(db: graph.Graph, kind: Kind, ids: list[str]) -> int:
    # A second graph read just before the delete, so that one wrong
    # read cannot delete the rows of a live node.
    live = await db.execute(kind.still_live, {'ids': ids}, ['id'])
    ids = sorted(set(ids) - {str(graph.parse_agtype(r['id'])) for r in live})
    if not ids:
        return 0
    where = f'has({{ids:Array(String)}}, {kind.column})'
    deleted = 0
    for table in kind.tables:
        rows = await clickhouse.query(
            f'SELECT count() AS c FROM imbi.{table} WHERE {where}',  # noqa: S608
            {'ids': ids},
        )
        count = int(rows[0]['c']) if rows else 0
        if not count:
            continue
        statement = (
            f'ALTER TABLE imbi.{table} DELETE'
            if table in _MUTATE
            else f'DELETE FROM imbi.{table}'  # noqa: S608
        )
        await clickhouse.command(
            f'{statement} WHERE {where} SETTINGS mutations_sync = 2',
            {'ids': ids},
        )
        deleted += count
    return deleted
