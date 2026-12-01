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

from imbi.api import clickhouse_orgs
from imbi.common import graph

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


# The ClickHouse read rows written before they had ``org_id``, matched
# on their org slug (see :func:`imbi.api.clickhouse_orgs.fill`).
_READ_TABLES: tuple[str, ...] = (
    'document_read_events',
    'document_read_sessions',
)
_ORGS: typing.LiteralString = (
    'MATCH (o:Organization) WHERE o.id IS NOT NULL'
    ' RETURN o.slug AS slug, o.id AS id'
)


async def clickhouse_backfill(db: graph.Graph) -> int:
    """Fill ``org_id`` in on the document read rows in ClickHouse that
    have none, from their org slug; return the count of rows changed.

    A row of an organization that no longer has its slug keeps no
    ``org_id``.
    """
    records = await db.execute(_ORGS, {}, ['slug', 'id'])
    pairs = [
        (str(graph.parse_agtype(r['slug'])), str(graph.parse_agtype(r['id'])))
        for r in records
    ]
    changed = 0
    for table in _READ_TABLES:
        changed += await clickhouse_orgs.fill(
            table, 'org_id', 'org_slug', pairs
        )
    if changed:
        LOGGER.info('Filled org_id in on %d document read rows', changed)
    return changed
