"""Purge the ClickHouse rows of deleted projects and documents.

A project or document delete removes only the graph nodes. Its
ClickHouse rows stay. The ``orphan-purge`` maintenance operation finds
the project and document IDs that ClickHouse has and the graph does
not, and records each one in ``organizations.orphans`` when it first
finds it. When an ID was found ``IMBI_PURGE_GRACE_DAYS``
or more days ago, and the graph still does not have it, the operation
deletes its rows. So the grace period starts at the first run after the
delete, not at the delete. It also reaches the rows that the
organization purge cannot: rows with no organization ID, and rows of
projects deleted before this operation existed.

A row with an empty ``project_id`` or ``document_id`` is not an orphan.
The ticket, agent usage, and secret audit rows have a ``project_id``
but belong to a ticket or an organization, so they stay.

The operation also deletes the orphan uploads, with the same grace
period: an ``Upload`` node that has no organization (``org_id``) and
that no object value names (see :mod:`imbi.api.upload_orgs`), or an
attachment whose ticket is deleted. It deletes the S3 objects of the
upload, then the node.

It also deletes the agent memory of deleted projects, teams, and agents,
with the same grace period. A user delete removes the memory of the
person at once, because a new account can have the same email. This
operation removes what an edit wrote during the delete.
"""

import typing

from imbi.api import clickhouse_orgs, memory, models, storage, upload_orgs
from imbi.api.memory import subjects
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
            *clickhouse_orgs.TABLES,
            'operations_log',
            'score_latest_org_data',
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

_RECORD: typing.LiteralString = (
    'INSERT INTO organizations.orphans (kind, item_id)'
    ' SELECT %s, unnest(%s::text[]) ON CONFLICT DO NOTHING'
)
#: An ID that this run did not find was purged, or is live again.
_FORGET: typing.LiteralString = (
    'DELETE FROM organizations.orphans'
    ' WHERE kind = %s AND NOT item_id = ANY(%s)'
)
_DUE: typing.LiteralString = (
    'SELECT item_id FROM organizations.orphans'
    " WHERE kind = %s AND found_at <= NOW() - %s * INTERVAL '1 day'"
)


async def purge(db: graph.Graph, grace_days: int) -> int:
    """Record the orphans, delete the rows of the due ones, and return
    the count of rows deleted."""
    deleted = 0
    for kind in KINDS:
        deleted += await _purge_kind(db, kind, grace_days)
    deleted += await _purge_memory(db, grace_days)
    return deleted + await _purge_uploads(db, grace_days)


async def _purge_kind(db: graph.Graph, kind: Kind, grace_days: int) -> int:
    # ClickHouse first, then the graph: a node made after the ClickHouse
    # read has no ID in it, so it cannot show as an orphan.
    # ponytail: each run scans the keys of all history. If it gets slow,
    # record the delete on the project and document delete paths, and
    # keep this scan as a one-time backfill.
    union = ' UNION DISTINCT '.join(
        f'SELECT {kind.column} AS id FROM imbi.{table}'  # noqa: S608
        f" WHERE {kind.column} != ''"
        for table in kind.tables
    )
    rows = await clickhouse.query(f'SELECT DISTINCT id FROM ({union})')  # noqa: S608
    found = {str(row['id']) for row in rows}
    if found:
        live = await db.execute(kind.live, {}, ['id'])
        found -= {str(graph.parse_agtype(row['id'])) for row in live}
    ids = sorted(found)
    async with db.pool.connection() as conn:
        await conn.execute(_FORGET, (kind.name, ids))
        await conn.execute(_RECORD, (kind.name, ids))
        cursor = await conn.execute(_DUE, (kind.name, grace_days))
        due = sorted(str(row[0]) for row in await cursor.fetchall())
    deleted = 0
    chunk = clickhouse_orgs.CHUNK
    for start in range(0, len(due), chunk):
        deleted += await _delete(db, kind, due[start : start + chunk])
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
        deleted += await clickhouse_orgs.delete_rows(
            table, where, {'ids': ids}
        )
    return deleted


async def _purge_memory(db: graph.Graph, grace_days: int) -> int:
    rows = await memory.fetch(
        db,
        "SELECT DISTINCT split_part(path, '/', 1) || '/'"
        " || split_part(path, '/', 2) || '/' AS folder FROM memory.files",
    )
    gone = sorted(await subjects.deleted(db, {r['folder'] for r in rows}))
    async with db.pool.connection() as conn:
        await conn.execute(_FORGET, ('memory', gone))
        await conn.execute(_RECORD, ('memory', gone))
        cursor = await conn.execute(_DUE, ('memory', grace_days))
        due = {str(row[0]) for row in await cursor.fetchall()}
    deleted = 0
    # A second graph read just before the delete, as in _delete.
    for folder in sorted(await subjects.deleted(db, due)):
        async with db.pool.connection() as conn:
            deleted += await memory.purge(conn, None, folder)
    return deleted


async def _unlinked_uploads(db: graph.Graph) -> dict[str, models.Upload]:
    # ponytail: reads every upload, with the ticket attachments; page it
    # when the count gets large.
    uploads = await db.match(models.Upload)
    live: set[str] = set()
    ticket_ids = sorted({u.ticket_id for u in uploads if u.ticket_id})
    if ticket_ids:
        async with db.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT id::text FROM tickets.tickets'
                ' WHERE id = ANY(%s::uuid[])',
                (ticket_ids,),
            )
            live = {str(row[0]) for row in await cursor.fetchall()}
    return {
        u.id: u
        for u in uploads
        if not u.org_id or (u.ticket_id and u.ticket_id not in live)
    }


async def _purge_uploads(db: graph.Graph, grace_days: int) -> int:
    used = await upload_orgs.used_ids(db)
    ids = sorted((await _unlinked_uploads(db)).keys() - used)
    async with db.pool.connection() as conn:
        await conn.execute(_FORGET, ('upload', ids))
        await conn.execute(_RECORD, ('upload', ids))
        cursor = await conn.execute(_DUE, ('upload', grace_days))
        due = {str(row[0]) for row in await cursor.fetchall()}
    if not due:
        return 0
    # A second read of the links just before the delete, as in _delete.
    # ``used`` is from the start of the run.
    unlinked = await _unlinked_uploads(db)
    due = due & unlinked.keys() - used
    if not due:
        return 0
    async with storage.storage_hook() as client:
        return await upload_orgs.delete_uploads(
            db, client, [unlinked[i] for i in sorted(due)]
        )
