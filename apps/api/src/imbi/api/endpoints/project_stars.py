"""Per-user project stars.

A star is one person's bookmark on one project, held as a
``(:User)-[:STARRED {at}]->(:Project)`` edge. Stars are private to the
person: the projects list reports only whether the caller starred each
project (``ProjectListItem.starred``), never who else did.

The router mounts with ``PROJECT_MEMBER``, so the project is known to
be in the organization and the caller a member of it before a query
runs.

User lookups use ``WHERE me.email = ...`` rather than the ``{email: ...}``
map form: only the ``WHERE`` form can use the ``User.email`` index.
"""

import datetime
import typing

import fastapi

from imbi.api.auth import permissions
from imbi.common import graph

project_stars_router = fastapi.APIRouter(tags=['Projects'])


@project_stars_router.put('/star', status_code=204)
async def star_project(
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
) -> None:
    """Star the project as the calling principal. Idempotent."""
    # AGE implements MERGE but not ``ON CREATE SET``; ``coalesce``
    # keeps the original timestamp on a repeat star.
    query: typing.LiteralString = """
    MATCH (me:User), (p:Project {{id: {project_id}}})
    WHERE me.email = {principal}
    MERGE (me)-[s:STARRED]->(p)
    SET s.at = coalesce(s.at, {now})
    RETURN p.id AS id
    """
    records = await db.execute(
        query,
        {
            'principal': auth.principal_name,
            'project_id': project_id,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        columns=['id'],
    )
    if not records:
        # A service account has no ``User`` vertex to hold the star.
        raise fastapi.HTTPException(
            status_code=404, detail=f'Project {project_id!r} not found'
        )


@project_stars_router.delete('/star', status_code=204)
async def unstar_project(
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
) -> None:
    """Remove the caller's star. Idempotent."""
    query: typing.LiteralString = """
    MATCH (me:User)-[s:STARRED]->(:Project {{id: {project_id}}})
    WHERE me.email = {principal}
    DELETE s
    """
    await db.execute(
        query, {'principal': auth.principal_name, 'project_id': project_id}
    )


async def starred_project_ids(
    db: graph.Pool, principal: str, project_ids: list[str]
) -> set[str]:
    """The ids among ``project_ids`` that the principal starred."""
    query: typing.LiteralString = """
    MATCH (me:User)-[:STARRED]->(p:Project)
    WHERE me.email = {principal} AND p.id IN {project_ids}
    RETURN p.id AS id
    """
    records = await db.execute(
        query,
        {'principal': principal, 'project_ids': project_ids},
        columns=['id'],
    )
    return {str(graph.parse_agtype(r['id'])) for r in records}
