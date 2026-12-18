"""The claims of the PM agent (ADR 0040).

imbi-pm claims the work of the PM agent of an organization: a due wake of
one initiative, or the daily pass over all of them. It returns a result
for the claim, and Imbi marks it done. A claim with no result in
:data:`CLAIM_TIMEOUT` opens again.
"""

import datetime
import typing
import uuid

from psycopg import rows

from imbi.api import initiatives
from imbi.common import graph

Row = dict[str, typing.Any]

#: How often the PM agent passes over all the initiatives.
PASS_INTERVAL = datetime.timedelta(hours=24)

#: A claim with no result after this time opens again.
CLAIM_TIMEOUT = datetime.timedelta(minutes=10)

#: When the reasons that came after a claim are due.
NEXT_WAKE = datetime.timedelta(minutes=5)

# A wake of an initiative that ended has nothing to plan.
_ENDED: typing.LiteralString = (
    'DELETE FROM tickets.initiative_wakes AS w'
    ' USING tickets.initiatives AS i'
    ' WHERE i.id = w.initiative_id AND w.organization_id = %(org)s'
    " AND i.status <> 'active'"
)

_CLAIM_WAKE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes AS w'
    ' SET claim = gen_random_uuid(), claimed_at = now(), claimed = reasons'
    ' FROM tickets.initiatives AS i'
    ' WHERE i.id = w.initiative_id AND w.initiative_id = ('
    'SELECT initiative_id FROM tickets.initiative_wakes'
    ' WHERE organization_id = %(org)s AND due_at <= now()'
    ' AND (claimed_at IS NULL OR claimed_at <= now() - %(timeout)s)'
    ' ORDER BY due_at LIMIT 1 FOR UPDATE SKIP LOCKED)'
    ' RETURNING w.claim, w.reasons, i.key, i.name, i.guidance, i.notes'
)

_CLAIM_PASS: typing.LiteralString = (
    'UPDATE tickets.pm_agents'
    ' SET pass_claim = gen_random_uuid(), pass_claimed_at = now()'
    ' WHERE organization_id = %(org)s'
    ' AND (passed_at IS NULL OR passed_at <= now() - %(interval)s)'
    ' AND (pass_claimed_at IS NULL OR pass_claimed_at <= now() - %(timeout)s)'
    ' RETURNING pass_claim'
)

# The reasons that came after the claim stay, due again later.
_WAKE_DONE: typing.LiteralString = (
    'UPDATE tickets.initiative_wakes'
    ' SET reasons = reasons'
    ' - ARRAY(SELECT jsonb_array_elements_text(claimed)),'
    " claim = NULL, claimed_at = NULL, claimed = '[]',"
    ' due_at = now() + %(next)s'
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
    setting = await initiatives.pm_agent(db, org_id)
    if setting is None or not setting['enabled'] or setting['paused']:
        return None
    params = {
        'org': org_id,
        'timeout': CLAIM_TIMEOUT,
        'interval': PASS_INTERVAL,
    }
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(_ENDED, params)
        await cursor.execute(_CLAIM_WAKE, params)
        if (row := await cursor.fetchone()) is not None:
            return {
                'id': row['claim'],
                'kind': 'wake',
                'initiative': {
                    k: row[k] for k in ('key', 'name', 'guidance', 'notes')
                },
                'reasons': row['reasons'],
                'initiatives': [],
            }
        await cursor.execute(_CLAIM_PASS, params)
        if (row := await cursor.fetchone()) is None:
            return None
    return {
        'id': row['pass_claim'],
        'kind': 'pass',
        'initiative': None,
        'reasons': [],
        'initiatives': [
            i
            for i in await initiatives.list_all(db, org_id)
            if i['status'] == 'active'
        ],
    }


async def done(db: graph.Graph, org_id: str, claim_id: uuid.UUID) -> bool:
    """Mark a claim done. False: the organization has no such open
    claim."""
    params = {'org': org_id, 'claim': claim_id, 'next': NEXT_WAKE}
    async with db.pool.connection() as conn:
        cursor = await conn.execute(_WAKE_DONE, params)
        if (row := await cursor.fetchone()) is not None:
            await conn.execute(
                'DELETE FROM tickets.initiative_wakes'
                " WHERE initiative_id = %s AND reasons = '[]'",
                (row[0],),
            )
            return True
        cursor = await conn.execute(_PASS_DONE, params)
        return cursor.rowcount == 1
