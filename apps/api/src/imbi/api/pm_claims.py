"""The claims of the PM agent (ADR 0040).

imbi-pm claims the work of the PM agent of an organization: a due wake of
one initiative, or the daily pass over all of them. It returns a result
for the claim, and Imbi marks it done. A claim with no result in
:data:`CLAIM_TIMEOUT` opens again.
"""

import datetime
import re
import typing
import uuid

import psycopg
from psycopg import rows

from imbi.api import initiative_targets, initiatives
from imbi.api.tickets import wakes
from imbi.common import graph

Row = dict[str, typing.Any]

#: How often the PM agent passes over all the initiatives.
PASS_INTERVAL = datetime.timedelta(hours=24)

#: A claim with no result after this time opens again.
CLAIM_TIMEOUT = datetime.timedelta(minutes=10)

# The PM agent is on and not paused. A claim takes the reasons; a claim
# that timed out keeps the reasons that it took.
_CLAIM_WAKE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes AS w'
    ' SET claim = gen_random_uuid(), claimed_at = now(),'
    " claimed = claimed || reasons, reasons = '[]'"
    ' FROM tickets.initiatives AS i'
    ' WHERE i.id = w.initiative_id AND w.initiative_id = ('
    'SELECT x.initiative_id FROM tickets.initiative_wakes AS x'
    ' JOIN tickets.pm_agents AS p ON p.organization_id = x.organization_id'
    # A wake from before its initiative ended waits; the row goes when
    # the initiative is deleted.
    ' JOIN tickets.initiatives AS e ON e.id = x.initiative_id'
    " AND e.status = 'active'"
    ' WHERE x.organization_id = %(org)s AND p.enabled AND NOT p.paused'
    ' AND x.due_at <= now()'
    ' AND (x.claimed_at IS NULL OR x.claimed_at <= now() - %(timeout)s)'
    ' ORDER BY x.due_at LIMIT 1 FOR UPDATE OF x SKIP LOCKED)'
    ' RETURNING w.claim, w.claimed, i.id, i.key, i.name, i.guidance,'
    ' i.notes, i.target'
)

_CLAIM_PASS: typing.LiteralString = (
    'UPDATE tickets.pm_agents'
    ' SET pass_claim = gen_random_uuid(), pass_claimed_at = now()'
    ' WHERE organization_id = %(org)s AND enabled AND NOT paused'
    ' AND (passed_at IS NULL OR passed_at <= now() - %(interval)s)'
    ' AND (pass_claimed_at IS NULL OR pass_claimed_at <= now() - %(timeout)s)'
    ' RETURNING pass_claim'
)

# ponytail: bounded facts for a wake, and no diff of a spec. Page the
# tickets, or send a diff, when these limits cut real work.
#: The most open tickets of the initiative that a wake gives.
MAX_TICKETS = 100
#: The most characters of the text of a changed document that a wake
#: gives.
MAX_DOCUMENT_TEXT = 8000
#: The most characters of the description of each open ticket.
MAX_TICKET_TEXT = 500
#: The most characters of the spec line of each open ticket.
MAX_SPEC = 200

#: A reason of :func:`initiatives.wake_for_document`: the document id.
_CHANGED = re.compile(r'document\.changed (\S+) v\d+')

# The spec of a ticket of the PM agent is a line of its description.
_OPEN_TICKETS: typing.LiteralString = (
    'SELECT short_id, title, status,'
    ' coalesce(assignee, agent_id) AS assignee,'
    " left(substring(description FROM 'Spec: [^\\n]*'), %s) AS spec,"
    ' left(description, %s) AS description'
    ' FROM tickets.tickets WHERE organization_id = %s'
    " AND initiative_id = %s AND status <> 'closed'"
    ' ORDER BY created_at, id LIMIT %s'
)

_CONTENT: typing.LiteralString = (
    'MATCH (d:Document {{id: {id}}}) RETURN d.content AS content'
)

# The reasons that came after the claim stay, due again later.
_WAKE_DONE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes'
    " SET claim = NULL, claimed_at = NULL, claimed = '[]',"
    ' due_at = now() + %(delay)s'
    ' WHERE organization_id = %(org)s AND claim = %(claim)s'
    ' RETURNING initiative_id'
)

_PASS_DONE: typing.LiteralString = (
    'UPDATE tickets.pm_agents'
    ' SET passed_at = now(), pass_claim = NULL, pass_claimed_at = NULL'
    ' WHERE organization_id = %(org)s AND pass_claim = %(claim)s'
)


async def claim(db: graph.Graph, org_id: str) -> Row | None:
    """Claim the next work of the PM agent of the organization: the
    oldest due wake, else the daily pass. None: no work, or the PM agent
    is off or paused."""
    params = {
        'org': org_id,
        'timeout': CLAIM_TIMEOUT,
        'interval': PASS_INTERVAL,
    }
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(_CLAIM_WAKE, params)
        wake = await cursor.fetchone()
        claimed = None
        if wake is None:
            await cursor.execute(_CLAIM_PASS, params)
            claimed = await cursor.fetchone()
    # Read the documents after the claim commits and gives its connection
    # back to the pool.
    if wake is not None:
        return {
            'id': wake['claim'],
            'kind': 'wake',
            'initiative': {
                **{k: wake[k] for k in ('key', 'name', 'guidance', 'notes')},
                'documents': await _documents(db, wake),
                'tickets': await _open_tickets(db, org_id, wake['id']),
                'coverage': await _coverage(db, org_id, wake),
            },
            'reasons': wake['claimed'],
            'initiatives': [],
        }
    if claimed is None:
        return None
    return {
        'id': claimed['pass_claim'],
        'kind': 'pass',
        'initiative': None,
        'reasons': [],
        'initiatives': [
            i
            for i in await initiatives.list_all(db, org_id)
            if i['status'] == 'active'
        ],
    }


async def _documents(db: graph.Graph, wake: Row) -> list[Row]:
    """The documents of the initiative. A document that a reason of the
    wake names as changed also has its text."""
    found = await initiatives.documents(db, wake['id'])
    changed = {
        match[1]
        for reason in wake['claimed']
        if (match := _CHANGED.match(reason))
    }
    for document in found:
        if document['id'] in changed:
            records = await db.execute(
                _CONTENT, {'id': document['id']}, ['content']
            )
            content = (
                graph.parse_agtype(records[0]['content']) if records else None
            )
            document['text'] = str(content or '')[:MAX_DOCUMENT_TEXT]
    return found


async def _open_tickets(
    db: graph.Graph, org_id: str, initiative_id: uuid.UUID
) -> list[Row]:
    """The open tickets of the initiative, oldest first."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            _OPEN_TICKETS,
            (MAX_SPEC, MAX_TICKET_TEXT, org_id, initiative_id, MAX_TICKETS),
        )
        return await cursor.fetchall()


async def _coverage(db: graph.Graph, org_id: str, wake: Row) -> Row | None:
    """The coverage of the target, with the slugs of the covered projects
    that have no ticket yet (PRD K3). None: no target."""
    if not wake['target']:
        return None
    found = await initiative_targets.coverage(
        db, org_id, wake['id'], wake['target']
    )
    projects = found.pop('projects')
    no_ticket = [p['slug'] for p in projects if p['state'] == 'none']
    return {**found, 'no_ticket': no_ticket[:MAX_TICKETS]}


class Done(typing.NamedTuple):
    """A claim that is done."""

    #: The initiative of a wake. None: the daily pass.
    initiative_id: uuid.UUID | None


async def done(
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    claim_id: uuid.UUID,
) -> Done | None:
    """Mark a claim done, in the transaction of ``conn``. None: the
    organization has no such open claim."""
    params = {'org': org_id, 'claim': claim_id, 'delay': wakes.DELAY}
    cursor = await conn.execute(_WAKE_DONE, params)
    if (row := await cursor.fetchone()) is not None:
        await conn.execute(
            'DELETE FROM tickets.initiative_wakes'
            " WHERE initiative_id = %s AND reasons = '[]'",
            (row[0],),
        )
        return Done(row[0])
    cursor = await conn.execute(_PASS_DONE, params)
    return Done(None) if cursor.rowcount == 1 else None
