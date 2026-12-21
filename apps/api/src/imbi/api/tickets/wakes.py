"""The wakes of the PM agent (ADR 0040).

A change to an initiative or to one of its tickets adds a reason to the
wake row of the initiative. imbi-pm claims the due rows through
:mod:`imbi.api.pm_claims`.
"""

import datetime
import typing
import uuid

import psycopg

if typing.TYPE_CHECKING:
    from imbi.api.tickets import store

#: The ticket events that wake the PM agent (PRD E6). A
#: ``state.changed`` wakes it only when the ticket closes.
EVENTS = frozenset(
    {
        'ticket.created',
        'handed_off',
        'assignee.changed',
        'turn',
        'request.resolved',
    }
)

#: The most reasons that a wake keeps.
MAX_REASONS = 50

#: How long after the first change a wake is due.
DELAY = datetime.timedelta(minutes=5)

# Only for an active initiative of an organization with the PM agent on.
# An initiative that ends has nothing to plan; its row goes with it.
# ponytail: the upsert locks the wake row of the initiative until the
# commit, so changes of one initiative commit one after the other; an
# append-only row for each reason removes that if it matters.
_WAKE: typing.LiteralString = (
    'INSERT INTO tickets.initiative_wakes AS w'
    ' (initiative_id, organization_id, due_at, reasons)'
    ' SELECT %(initiative)s, %(org)s, now() + %(delay)s,'
    ' jsonb_build_array(%(reason)s::text) FROM tickets.pm_agents AS p'
    ' JOIN tickets.initiatives AS i ON i.id = %(initiative)s'
    " AND i.status = 'active'"
    ' WHERE p.organization_id = %(org)s AND p.enabled'
    ' ON CONFLICT (initiative_id) DO UPDATE'
    ' SET reasons = w.reasons || excluded.reasons'
    ' WHERE NOT w.reasons @> excluded.reasons'
    ' AND jsonb_array_length(w.reasons) < %(most)s'
)


def wakes(
    event_type: str,
    payload: typing.Mapping[str, object],
    actor: store.Actor,
) -> bool:
    """Whether a ticket event of this type wakes the PM agent. A change
    that a proposal of the PM agent made does not. A turn of an agent
    does not: agents write many, and they are not replies."""
    if not actor.wakes_pm:
        return False
    if event_type == 'turn':
        return actor.kind not in ('agent', 'subagent')
    if event_type == 'state.changed':
        return payload.get('to') == 'closed'
    if event_type == 'request.opened':
        # A question that goes to the PM agent (PRD H3).
        return payload.get('answerer_kind') == 'pm'
    return event_type in EVENTS


async def wake(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    initiative_id: uuid.UUID,
    reason: str,
) -> None:
    """Add ``reason`` to the wake of the initiative. The first reason
    makes it due in 5 minutes; the others do not move that time."""
    await conn.execute(
        _WAKE,
        {
            'initiative': initiative_id,
            'org': organization_id,
            'reason': reason,
            'delay': DELAY,
            'most': MAX_REASONS,
        },
    )
