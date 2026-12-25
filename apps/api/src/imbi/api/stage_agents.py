"""Find the agent or the team that holds a stage of a process (ADR
0039).

The ticket store moves tickets in PostgreSQL, and the agents and the
owners of projects are in the graph. :func:`hook` gives the store these
lookups.
"""

import contextlib
import functools
from collections import abc

import fastapi

from imbi.api import teams, tickets
from imbi.api.endpoints import harness
from imbi.api.endpoints import tickets as tickets_api
from imbi.common import graph


async def find(
    db: graph.Graph, organization_id: str, agent_id: str
) -> tickets.HandOff | None:
    """Return the agent as an assignee, with the versions that it has
    now. ``None``: it is gone or disabled."""
    slugs = await harness.organization_slugs(db, [organization_id])
    if organization_id not in slugs:
        return None
    try:
        return await tickets_api.agent_assignee(
            db, slugs[organization_id], agent_id, by_id=True
        )
    except fastapi.HTTPException:
        return None


async def owner(
    db: graph.Graph, organization_id: str, project_ids: list[str]
) -> str | None:
    """Return the id of the team that owns each of the projects. ``None``:
    a project has no owner, or more than one team owns them."""
    found: set[str | None] = set()
    for project_id in project_ids:
        owners = await teams.owner_ids(db, organization_id, [project_id])
        found.add(owners[0] if len(owners) == 1 else None)
    return found.pop() if len(found) == 1 else None


def register(db: graph.Graph) -> None:
    tickets.register_agent_resolver(functools.partial(find, db))
    tickets.register_owner_resolver(functools.partial(owner, db))


@contextlib.asynccontextmanager
async def hook() -> abc.AsyncGenerator[None]:
    """Put it after the lifespan of the graph."""
    # Imported here: imbi.api.lifespans imports much of the app.
    from imbi.api import lifespans

    db = lifespans.get_graph()
    if db is None:
        raise RuntimeError('the graph is not open')
    register(db)
    try:
        yield
    finally:
        tickets.register_agent_resolver(None)
        tickets.register_owner_resolver(None)
