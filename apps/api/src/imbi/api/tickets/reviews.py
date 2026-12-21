"""The review limit of a team (PRD G7).

The review queue of a team is its tickets in ``needs_review``. When the
queue has at least the review limit of the team, its new agent work
waits: the claim of a runner skips it, and it stays ``queued`` in its
place. Work that started (a chain) goes on.
"""

import typing

from psycopg import rows

type Row = dict[str, typing.Any]

#: The queue of the team of ticket ``t`` is full: ``t`` waits. The
#: subquery does not refer to ``t``, so Postgres runs it one time.
#: ``team_id IS NOT NULL`` is necessary: a NULL in ``IN`` gives NULL.
QUEUE_FULL: typing.LiteralString = (
    't.team_id IS NOT NULL AND (t.organization_id, t.team_id) IN ('
    'SELECT rl.organization_id, rl.team_id'
    ' FROM tickets.team_review_limits AS rl WHERE rl.review_limit <= ('
    'SELECT count(*) FROM tickets.tickets AS rv'
    ' WHERE rv.organization_id = rl.organization_id'
    " AND rv.team_id = rl.team_id AND rv.status = 'needs_review'))"
)

_READ: typing.LiteralString = (
    'SELECT (SELECT review_limit FROM tickets.team_review_limits'
    ' WHERE organization_id = %(org)s AND team_id = %(team)s)'
    ' AS review_limit,'
    ' (SELECT count(*) FROM tickets.tickets WHERE organization_id = %(org)s'
    " AND team_id = %(team)s AND status = 'needs_review') AS waiting"
)


async def read(conn: typing.Any, org_id: str, team_id: str) -> Row:
    """``{review_limit, waiting}``: the limit (None: no limit) and the
    tickets of the team that wait for a review now."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(_READ, {'org': org_id, 'team': team_id})
        row: Row = await cursor.fetchone()
        return row


async def write(
    conn: typing.Any,
    org_id: str,
    team_id: str,
    review_limit: int | None,
    actor: str,
) -> Row:
    """Set the limit of the team; None removes it. Return :func:`read`."""
    if review_limit is None:
        await delete(conn, org_id, team_id)
    else:
        await conn.execute(
            'INSERT INTO tickets.team_review_limits'
            ' (organization_id, team_id, review_limit, updated_by)'
            ' VALUES (%s, %s, %s, %s) ON CONFLICT (organization_id, team_id)'
            ' DO UPDATE SET review_limit = EXCLUDED.review_limit,'
            ' updated_by = EXCLUDED.updated_by, updated_at = now()',
            (org_id, team_id, review_limit, actor),
        )
    return await read(conn, org_id, team_id)


async def delete(conn: typing.Any, org_id: str, team_id: str) -> None:
    """Remove the limit of the team."""
    await conn.execute(
        'DELETE FROM tickets.team_review_limits'
        ' WHERE organization_id = %s AND team_id = %s',
        (org_id, team_id),
    )
