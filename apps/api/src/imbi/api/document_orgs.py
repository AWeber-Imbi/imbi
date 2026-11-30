"""Link existing documents to their organization.

A ``Document`` now has a ``BELONGS_TO`` edge to its organization. Before
that change, only user documents had it, and the organization of a
project or project-type document came from its attachment. The
``document-org-backfill`` maintenance operation runs :func:`backfill`
one time after the upgrade.

The organization is the one of the attachment. A user document with no
edge (one made before issue #414) gets the organization of the user
when the user is in exactly one. A document that has no organization
after this (its attachment was deleted, or its user is in no or many
organizations) is logged and keeps no edge: no organization shows it.
"""

import logging
import typing

from imbi.common import clickhouse, graph

LOGGER = logging.getLogger(__name__)

_TAIL: typing.LiteralString = """
WHERE NOT EXISTS((d)-[:BELONGS_TO]->(:Organization))
WITH d, collect(DISTINCT o) AS orgs
WHERE size(orgs) = 1
WITH d, head(orgs) AS o
CREATE (d)-[:BELONGS_TO]->(o)
RETURN d.id AS id
"""
#: The organization of each attachment kind, bound as ``o``.
_HEADS: tuple[typing.LiteralString, ...] = (
    """
MATCH (d:Document)-[:ATTACHED_TO]->(:Project)
      -[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o:Organization)
""",
    """
MATCH (d:Document)-[:ATTACHED_TO]->(:ProjectType)
      -[:BELONGS_TO]->(o:Organization)
""",
    """
MATCH (d:Document)-[:ATTACHED_TO]->(:User)-[:MEMBER_OF]->(o:Organization)
""",
)
_UNPLACED: typing.LiteralString = """
MATCH (d:Document)
WHERE NOT EXISTS((d)-[:BELONGS_TO]->(:Organization))
RETURN d.id AS id
"""


async def backfill(db: graph.Graph) -> int:
    """Link each document that has no organization to the organization
    of its attachment; return the count of documents linked."""
    linked = 0
    for head in _HEADS:
        linked += len(await db.execute(head + _TAIL, {}, ['id']))
    for record in await db.execute(_UNPLACED, {}, ['id']):
        LOGGER.warning(
            'Document %s has no organization: its attachment is gone, or '
            'its user is in no or many organizations',
            graph.parse_agtype(record['id']),
        )
    if linked:
        LOGGER.info('Linked %d documents to an organization', linked)
    return linked


# The ClickHouse rows of documents written before they had ``org_id``.
# Read rows have the org slug; version rows have only the document ID.
# ``mutations_sync = 2`` waits until every replica has the change, so
# the next run sees it. The WHERE matches only rows without ``org_id``,
# so a re-run changes nothing that an earlier run filled in.
_SLUG_TABLES: tuple[str, ...] = (
    'document_read_events',
    'document_read_sessions',
)
_ORGS: typing.LiteralString = (
    'MATCH (o:Organization) WHERE o.id IS NOT NULL'
    ' RETURN o.slug AS slug, o.id AS id'
)
_DOCUMENT_ORG_IDS: typing.LiteralString = (
    'MATCH (d:Document)-[:BELONGS_TO]->(o:Organization)'
    ' WHERE o.id IS NOT NULL'
    ' RETURN d.id AS id, o.id AS org_id'
)
# Two parallel arrays, not a Map: the driver sends a dict parameter as
# JSON, which ClickHouse cannot parse as a Map.
_MISSING = (
    "SELECT count() AS c FROM imbi.{table} WHERE org_id = ''"
    ' AND has({{keys:Array(String)}}, {key})'
)
_FILL = (
    'ALTER TABLE imbi.{table} UPDATE org_id = transform('
    "{key}, {{keys:Array(String)}}, {{ids:Array(String)}}, '')"
    " WHERE org_id = '' AND has({{keys:Array(String)}}, {key})"
    ' SETTINGS mutations_sync = 2'
)
#: Documents per version mutation. ClickHouse refuses a bound parameter
#: longer than 131072 bytes.
_CHUNK = 1000


async def _fill(table: str, key: str, ids: dict[str, str]) -> int:
    """Set ``org_id`` to ``ids[key]`` on the rows of ``table`` that have
    none; return the count of rows changed."""
    if not ids:
        return 0
    params = {'keys': list(ids), 'ids': list(ids.values())}
    rows = await clickhouse.query(
        _MISSING.format(table=table, key=key), params
    )
    missing = int(rows[0]['c']) if rows else 0
    if missing:
        await clickhouse.command(_FILL.format(table=table, key=key), params)
    return missing


async def clickhouse_backfill(db: graph.Graph) -> int:
    """Fill ``org_id`` in on the document read and version rows in
    ClickHouse that have none; return the count of rows changed.

    A read row of an organization that no longer exists, or a version
    row of a document that has no organization, keeps no ``org_id``.
    """
    orgs = {
        str(graph.parse_agtype(r['slug'])): str(graph.parse_agtype(r['id']))
        for r in await db.execute(_ORGS, {}, ['slug', 'id'])
    }
    changed = 0
    for table in _SLUG_TABLES:
        changed += await _fill(table, 'org_slug', orgs)
    documents = [
        (
            str(graph.parse_agtype(r['id'])),
            str(graph.parse_agtype(r['org_id'])),
        )
        for r in await db.execute(_DOCUMENT_ORG_IDS, {}, ['id', 'org_id'])
    ]
    for start in range(0, len(documents), _CHUNK):
        changed += await _fill(
            'document_versions',
            'document_id',
            dict(documents[start : start + _CHUNK]),
        )
    if changed:
        LOGGER.info('Filled org_id in on %d document rows', changed)
    return changed
