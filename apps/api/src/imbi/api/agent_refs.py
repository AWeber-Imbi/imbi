"""Find the agents of an organization in the graph, by slug or by id."""

import typing
from collections import abc

from imbi.common import graph

_BY_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE a.slug IN {values}
RETURN a.slug AS key, a.id AS value
"""

_BY_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE a.id IN {values}
RETURN a.id AS key, a.slug AS value
"""


async def ids_by_slug(
    db: graph.Graph, org_id: str, slugs: abc.Set[str]
) -> dict[str, str]:
    """Return ``{slug: id}`` for the agents of the org with these slugs.
    A slug that is not an agent of the org is not in the result."""
    return await _find(db, org_id, _BY_SLUG_QUERY, slugs)


async def slugs_by_id(
    db: graph.Graph, org_id: str, ids: abc.Set[str]
) -> dict[str, str]:
    """Return ``{id: slug}`` for the agents of the org with these ids.
    An id that is not an agent of the org is not in the result."""
    return await _find(db, org_id, _BY_ID_QUERY, ids)


async def _find(
    db: graph.Graph,
    org_id: str,
    query: typing.LiteralString,
    values: abc.Set[str],
) -> dict[str, str]:
    if not values:
        return {}
    records = await db.execute(
        query, {'org_id': org_id, 'values': sorted(values)}, ['key', 'value']
    )
    return {
        str(graph.parse_agtype(r['key'])): str(graph.parse_agtype(r['value']))
        for r in records
    }
