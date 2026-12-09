"""Duplicate-Release merge.

One tag names one ``Release`` of a project, but AGE has no composite
unique constraint, and before every tag write took the project's
release lock (#1402) a race could put one tag on two nodes.  This finds
those duplicates and, in merge mode, folds each group into one node.

The survivor is the Release whose promote is in flight, else the oldest.
Its deployments, blockers and environment edges come from the others,
which are then deleted.  The survivor keeps its own properties, and the
``USES_COMPONENT_RELEASE`` edges of a deleted node go with it.
"""

from __future__ import annotations

import logging
import typing

from imbi.api.endpoints import releases
from imbi.api.release_promote import service as release_promote_service
from imbi.common import graph

LOGGER = logging.getLogger(__name__)


class DuplicateSummary(typing.NamedTuple):
    """What one project's duplicate-release check found (or merged)."""

    #: Tags that more than one Release of the project carries.
    tags: int = 0
    #: Releases that are not the survivor of their tag.
    duplicates: int = 0
    merged: int = 0
    #: Tags with more than one promote in flight; left alone.
    skipped: int = 0


_TAGGED_RELEASES: typing.Final[typing.LiteralString] = (
    """
MATCH (:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
WHERE r.tag IS NOT NULL
RETURN r.id AS id, r.tag AS tag, r.created_at AS created_at,
       """
    + release_promote_service.promote_in_flight('r')
    + ' AS in_flight'
)

# Each statement links the survivor ``s`` to what the duplicate ``d``
# points at by one edge type; the delete of ``d`` then drops its own
# edges.  None of these edges carries properties.
_MOVE_EDGES: typing.Final[tuple[typing.LiteralString, ...]] = tuple(
    'MATCH (s:Release {{id: {survivor}}}),'
    ' (d:Release {{id: {duplicate}}})-[:' + edge + ']->(n)'
    ' MERGE (s)-[:' + edge + ']->(n)'
    ' RETURN 1 AS ok'
    for edge in ('HAS_DEPLOYMENT', 'BLOCKED_BY', 'DEPLOYED_TO')
)

_DELETE_DUPLICATE: typing.Final[typing.LiteralString] = """
MATCH (d:Release {{id: {duplicate}}})
DETACH DELETE d
RETURN 1 AS ok
"""


class _Release(typing.NamedTuple):
    id: str
    created_at: str
    in_flight: bool


def _survivor(group: list[_Release]) -> _Release | None:
    """The Release a tag's group folds into; ``None`` when ambiguous."""
    in_flight = [release for release in group if release.in_flight]
    if len(in_flight) > 1:
        return None
    if in_flight:
        return in_flight[0]
    return min(group, key=lambda release: (release.created_at, release.id))


async def merge_duplicate_releases(
    db: graph.Graph,
    project_id: str,
    *,
    dry_run: bool = False,
) -> DuplicateSummary:
    """Fold the Releases that share a tag on *project_id* into one each.

    The merge runs in one transaction under
    :func:`releases.release_lock_key`, so no Release write of the project
    interleaves.  A tag with more than one promote in flight is skipped:
    either node may be the one the promote finishes on.  With *dry_run*
    set nothing is written, no lock is taken, and the duplicates are
    logged.
    """

    async def work(execute: graph.CypherExecute) -> DuplicateSummary:
        rows = await execute(
            _TAGGED_RELEASES,
            {
                'project_id': project_id,
                'stale_before': release_promote_service.stale_before(),
            },
            ['id', 'tag', 'created_at', 'in_flight'],
        )
        groups: dict[str, list[_Release]] = {}
        for row in rows:
            groups.setdefault(str(graph.parse_agtype(row['tag'])), []).append(
                _Release(
                    str(graph.parse_agtype(row['id'])),
                    str(graph.parse_agtype(row['created_at']) or ''),
                    graph.parse_agtype(row['in_flight']) is True,
                )
            )
        tags = duplicates_found = merged = skipped = 0
        for tag, group in groups.items():
            if len(group) < 2:
                continue
            tags += 1
            duplicates_found += len(group) - 1
            survivor = _survivor(group)
            if survivor is None:
                LOGGER.warning(
                    'release-duplicate: project %s tag %s has %d promotes '
                    'in flight; left alone',
                    project_id,
                    tag,
                    len(group),
                )
                skipped += 1
                continue
            duplicates = [r.id for r in group if r is not survivor]
            LOGGER.info(
                'release-duplicate%s: project %s tag %s keeps %s, %s %s',
                ' dry run' if dry_run else '',
                project_id,
                tag,
                survivor.id,
                'would merge' if dry_run else 'merges',
                ', '.join(duplicates),
            )
            if dry_run:
                continue
            for duplicate in duplicates:
                params = {'survivor': survivor.id, 'duplicate': duplicate}
                for query in (*_MOVE_EDGES, _DELETE_DUPLICATE):
                    await execute(query, params, ['ok'])
            merged += len(duplicates)
        return DuplicateSummary(tags, duplicates_found, merged, skipped)

    if dry_run:
        return await work(db.execute)
    return await db.locked(releases.release_lock_key(project_id), work)
