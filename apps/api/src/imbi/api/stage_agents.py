"""Find the agent that holds a stage of a process (ADR 0039).

The ticket store moves tickets in PostgreSQL, and the agents are in the
graph. :func:`hook` gives the store this lookup.
"""

import contextlib
import functools
from collections import abc

import fastapi

from imbi.api import tickets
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


def register(db: graph.Graph) -> None:
    tickets.register_agent_resolver(functools.partial(find, db))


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
