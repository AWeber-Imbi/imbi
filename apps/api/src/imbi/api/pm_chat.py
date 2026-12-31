"""The conversation of the people of an initiative with the PM agent
(ADR 0040).

A person runs the PM agent, with or without a message, and the wake is
due at once. The claim gives the PM agent the recent messages and marks
the runs that wait for an answer. Its result holds the reply and its
reasoning. A model call that fails is recorded too.

A ``person`` row is one run: its ``body`` is the message, or empty.
A ``team`` row is from a person to the people: it is never a run.
"""

import datetime
import typing
import uuid

import psycopg
from psycopg import rows

from imbi.api.tickets import store
from imbi.common import graph

type Row = dict[str, typing.Any]

#: The most messages that the API returns.
MAX_LISTED = 200
#: The newest messages between people that a wake gives, apart from
#: :data:`MAX_CLAIMED`, so that they do not push out the others. Only those
#: from a person who can direct the PM agent (``for_pm``).
MAX_TEAM = 10
#: The newest messages that a wake gives to the PM agent. The runs that the
#: claim has to answer are given too, when they are older than these. It is
#: also the most runs that can wait, so that a claim stays bounded.
MAX_CLAIMED = 20

_COLUMNS: typing.LiteralString = (
    'id, kind, author, body, reasoning, claim, created_at,'
    " kind = 'person' AND NOT answered AS waiting"
)

# Due now, not after `wakes.DELAY`: a person waits for the answer.
_WAKE_NOW: typing.LiteralString = (
    'INSERT INTO tickets.initiative_wakes AS w'
    ' (initiative_id, organization_id, due_at, reasons)'
    ' VALUES (%(initiative)s, %(org)s, now(),'
    ' jsonb_build_array(%(reason)s::text))'
    ' ON CONFLICT (initiative_id) DO UPDATE'
    ' SET reasons = w.reasons || excluded.reasons, due_at = now()'
)


async def add(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    initiative_id: uuid.UUID,
    kind: typing.Literal['person', 'team', 'pm', 'error'],
    author: str,
    body: str,
    reasoning: str = '',
    claim_id: uuid.UUID | None = None,
    for_pm: bool = False,
) -> Row:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'INSERT INTO tickets.pm_messages (organization_id,'  # noqa: S608
            ' initiative_id, kind, author, body, reasoning, claim, for_pm)'
            ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING ' + _COLUMNS,
            (
                org_id,
                initiative_id,
                kind,
                author,
                body,
                reasoning,
                claim_id,
                for_pm,
            ),
        )
        return typing.cast('Row', await cursor.fetchone())


async def run(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    author: str,
    body: str,
) -> Row | None:
    """Store a run that a person asked for, and make the wake due now.
    None: :data:`MAX_CLAIMED` runs wait for an answer already."""
    async with db.pool.connection() as conn, conn.transaction():
        # One run at a time for each initiative, so that the count holds.
        await conn.execute(
            'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
            (f'pm_run:{initiative_id}',),
        )
        cursor = await conn.execute(
            'SELECT count(*) FROM tickets.pm_messages'
            ' WHERE organization_id = %s AND initiative_id = %s'
            " AND kind = 'person' AND NOT answered",
            (org_id, initiative_id),
        )
        found = await cursor.fetchone()
        if found and found[0] >= MAX_CLAIMED:
            return None
        row = await add(conn, org_id, initiative_id, 'person', author, body)
        await conn.execute(
            _WAKE_NOW,
            {
                'initiative': initiative_id,
                'org': org_id,
                'reason': f'run.requested {row["id"]}',
            },
        )
    return row


async def recent(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    limit: int,
    claim_id: uuid.UUID | None = None,
) -> list[Row]:
    """The newest messages of the initiative, and all the runs that wait
    for the answer of ``claim_id``, oldest first."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT ' + _COLUMNS + ' FROM tickets.pm_messages'  # noqa: S608
            ' WHERE organization_id = %(org)s'
            ' AND initiative_id = %(initiative)s'
            " AND ((claim = %(claim)s AND kind = 'person' AND NOT answered)"
            ' OR id IN (SELECT id FROM tickets.pm_messages'
            ' WHERE organization_id = %(org)s'
            ' AND initiative_id = %(initiative)s'
            " AND kind <> 'team'"
            ' ORDER BY created_at DESC, id LIMIT %(limit)s)'
            ' OR id IN (SELECT id FROM tickets.pm_messages'
            ' WHERE organization_id = %(org)s'
            ' AND initiative_id = %(initiative)s'
            " AND kind = 'team' AND for_pm"
            ' ORDER BY created_at DESC, id LIMIT %(team)s))'
            ' ORDER BY created_at, id DESC',
            {
                'org': org_id,
                'initiative': initiative_id,
                'claim': claim_id,
                'limit': limit,
                'team': MAX_TEAM,
            },
        )
        return await cursor.fetchall()


async def post(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    author: str,
    body: str,
    for_pm: bool,
) -> Row:
    """Store a message to the people. It does not wake the PM agent.
    A later claim has it only with ``for_pm``."""
    async with db.pool.connection() as conn:
        return await add(
            conn,
            org_id,
            initiative_id,
            'team',
            author,
            body,
            for_pm=for_pm,
        )


async def page(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    limit: int,
    before: tuple[datetime.datetime, uuid.UUID] | None = None,
    q: str = '',
) -> list[Row]:
    """The messages before the cursor that have ``q`` in their text,
    newest first: at most ``limit`` and one more."""
    where: list[typing.LiteralString] = [
        'organization_id = %(org)s',
        'initiative_id = %(initiative)s',
    ]
    params: Row = {
        'org': org_id,
        'initiative': initiative_id,
        'limit': limit + 1,
    }
    if before:
        where.append('(created_at, id) < (%(at)s, %(id)s)')
        params['at'], params['id'] = before
    if q:
        where.append('body ILIKE %(q)s')
        params['q'] = f'%{store.escape_like(q)}%'
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT ' + _COLUMNS + ' FROM tickets.pm_messages'  # noqa: S608
            ' WHERE ' + ' AND '.join(where) + ' ORDER BY created_at DESC,'
            ' id DESC LIMIT %(limit)s',
            params,
        )
        return await cursor.fetchall()


async def take(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    initiative_id: uuid.UUID,
    claim_id: uuid.UUID,
) -> None:
    """Give the runs that wait for an answer to this claim. A claim that
    timed out gives them to the next one, and cannot take them back."""
    await conn.execute(
        'UPDATE tickets.pm_messages SET claim = %(claim)s'
        ' WHERE organization_id = %(org)s AND initiative_id = %(initiative)s'
        " AND kind = 'person' AND NOT answered"
        ' AND EXISTS (SELECT 1 FROM tickets.initiative_wakes'
        ' WHERE initiative_id = %(initiative)s AND claim = %(claim)s'
        ' FOR SHARE)',
        {'claim': claim_id, 'org': org_id, 'initiative': initiative_id},
    )


async def finish(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    initiative_id: uuid.UUID,
    claim_id: uuid.UUID,
    author: str,
    reply: str,
    summary: str,
    reasoning: str,
) -> None:
    """Record the answer of a claim that is done, and clear the last
    failure. A run that a person asked for always gets an answer; with
    no run, the PM agent does not speak: it asks with a proposal."""
    cursor = await conn.execute(
        'UPDATE tickets.pm_messages SET answered = TRUE'
        ' WHERE organization_id = %s AND initiative_id = %s'
        " AND claim = %s AND kind = 'person'",
        (org_id, initiative_id, claim_id),
    )
    if cursor.rowcount:
        await add(
            conn,
            org_id,
            initiative_id,
            'pm',
            author,
            reply or summary or 'No actions.',
            reasoning,
            claim_id,
        )
    await conn.execute(
        'UPDATE tickets.initiatives SET pm_failed_at = NULL,'
        ' pm_failure_code = NULL WHERE organization_id = %s AND id = %s'
        ' AND pm_failed_at IS NOT NULL',
        (org_id, initiative_id),
    )


async def failed(
    db: graph.Graph,
    org_id: str,
    claim_id: uuid.UUID,
    author: str,
    code: str,
    error: str,
) -> uuid.UUID | None:
    """Record that the model call of an open wake claim failed. The claim
    stays open, so it is tried again. A repeat of the newest error is not
    recorded again. Return the initiative of the wake. None: the
    organization has no such open wake."""
    async with db.pool.connection() as conn, conn.transaction():
        cursor = await conn.execute(
            'SELECT initiative_id FROM tickets.initiative_wakes'
            ' WHERE organization_id = %s AND claim = %s FOR UPDATE',
            (org_id, claim_id),
        )
        if (found := await cursor.fetchone()) is None:
            return None
        await conn.execute(
            'UPDATE tickets.initiatives SET pm_failed_at = now(),'
            ' pm_failure_code = %s WHERE organization_id = %s AND id = %s',
            (code, org_id, found[0]),
        )
        cursor = await conn.execute(
            'SELECT kind, body FROM tickets.pm_messages'
            ' WHERE organization_id = %s AND initiative_id = %s'
            " AND kind <> 'team' ORDER BY created_at DESC, id LIMIT 1",
            (org_id, found[0]),
        )
        if await cursor.fetchone() != ('error', error):
            await add(conn, org_id, found[0], 'error', author, error)
    return typing.cast('uuid.UUID', found[0])
