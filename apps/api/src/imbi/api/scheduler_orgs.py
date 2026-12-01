"""Fill the organization ID in on scheduler tasks and runs made before
they had it.

The ``scheduler-org-backfill`` maintenance operation runs :func:`backfill`
after the upgrade, when imbi-scheduler has added the ``organization_id``
column. A task gets the ID of the organization that its slug names now:
the organization of its ``api`` target first, then the organization of
the task, as imbi-scheduler uses them. A task with no organization, or
with the slug of a deleted organization, keeps none and is logged: only
a platform admin sees it. Then each ``scheduler_runs`` row gets the
organization ID of its task. A row of a deleted task is not changed.

The tasks are in the schema that ``IMBI_SCHEDULER_SCHEMA`` names, as in
imbi-scheduler.
"""

import logging
import os
import typing

from psycopg import sql

from imbi.api import clickhouse_orgs
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

_FILL: typing.LiteralString = (
    'UPDATE {tasks} AS t SET organization_id = m.id'
    ' FROM unnest(%s::text[], %s::text[]) AS m(slug, id)'
    ' WHERE t.organization_id IS NULL'
    " AND COALESCE(t.target->>'organization', t.organization) = m.slug"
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
