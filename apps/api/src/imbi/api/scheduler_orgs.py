"""Fill the organization ID in on scheduler tasks and runs made before
they had it.

The ``scheduler-org-backfill`` maintenance operation runs :func:`backfill`
after the upgrade, when imbi-scheduler has added the ``organization_id``
column and moved the organization of each ``api`` target to its task.
It logs each task of an organization whose path does not match an
imbi-api route under ``/organizations/<slug>``, and does not change it.
A task gets the ID of the organization that its slug names now. A task
with no organization, or with the slug of a deleted organization, keeps
none and is logged: only a platform admin sees it. Then each
``scheduler_runs`` row gets the organization ID of its task. A row of a
deleted task is not changed.

The tasks are in the schema that ``IMBI_SCHEDULER_SCHEMA`` names, as in
imbi-scheduler.
"""

import logging
import os
import typing

from psycopg import sql
from starlette import routing

from imbi.api import clickhouse_orgs
from imbi.api.endpoints import organizations
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

_ORG_TARGETS: typing.LiteralString = (
    "SELECT slug, target->>'method', target->>'path' FROM {tasks}"
    " WHERE organization IS NOT NULL AND target->>'kind' = 'api'"
    ' ORDER BY slug'
)
_FILL: typing.LiteralString = (
    'UPDATE {tasks} AS t SET organization_id = m.id'
    ' FROM unnest(%s::text[], %s::text[]) AS m(slug, id)'
    ' WHERE t.organization_id IS NULL AND t.organization = m.slug'
)
_UNPLACED: typing.LiteralString = (
    'SELECT slug FROM {tasks} WHERE organization_id IS NULL ORDER BY slug'
)
_PAIRS: typing.LiteralString = (
    'SELECT id::text, organization_id FROM {tasks}'
    ' WHERE organization_id IS NOT NULL'
)


async def backfill(db: graph.Graph) -> int:
    """Fill ``organization_id`` in on the tasks and runs that have none;
    return the count of tasks and rows changed."""
    orgs = await clickhouse_orgs.org_slug_ids(db)
    tasks = sql.Identifier(
        os.environ.get('IMBI_SCHEDULER_SCHEMA', 'scheduler'), 'tasks'
    )
    async with db.pool.connection() as conn:
        cursor = await conn.execute(sql.SQL(_ORG_TARGETS).format(tasks=tasks))
        for slug, method, path in await cursor.fetchall():
            if not runs_under_organization(method, path):
                LOGGER.warning(
                    'Scheduler task %r calls %s %s: no imbi-api route '
                    'matches it under /organizations/<slug>, so it fails '
                    'when it runs. Change its path or make it again',
                    slug,
                    method,
                    path,
                )
        cursor = await conn.execute(
            sql.SQL(_FILL).format(tasks=tasks),
            ([slug for slug, _ in orgs], [org_id for _, org_id in orgs]),
        )
        changed = cursor.rowcount
        cursor = await conn.execute(sql.SQL(_UNPLACED).format(tasks=tasks))
        for (slug,) in await cursor.fetchall():
            LOGGER.warning(
                'Scheduler task %r has no organization: only a platform '
                'admin sees it',
                slug,
            )
        cursor = await conn.execute(sql.SQL(_PAIRS).format(tasks=tasks))
        pairs = await cursor.fetchall()
    return changed + await clickhouse_orgs.fill(
        'scheduler_runs', 'organization_id', 'task_id', pairs
    )


def runs_under_organization(method: str, path: str) -> bool:
    """Return whether an imbi-api route of an organization matches
    `method` and `path`, with ``/organizations/<slug>`` in front.

    A path that is a Jinja template is not checked: it returns `True`.
    """
    if '{{' in path or '{%' in path:
        return True
    route_path = '/org' + path.split('?', 1)[0].rstrip('/')
    return any(
        route.matches({'type': 'http', 'path': p, 'method': method})[0]
        == routing.Match.FULL
        for route in organizations.org_router.routes
        for p in (route_path, route_path + '/')
    )
