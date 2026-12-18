"""The wakes of the PM agent (ADR 0040).

A change to an initiative or to one of its tickets adds a reason to the
wake row of the initiative. imbi-pm claims the due rows through
:mod:`imbi.api.pm_claims`.
"""

import typing
import uuid

import psycopg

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

# Only for an organization with the PM agent on.
# ponytail: the upsert locks the wake row of the initiative until the
# commit, so changes of one initiative commit one after the other; an
# append-only row for each reason removes that if it matters.
_WAKE: typing.LiteralString = (
    'INSERT INTO tickets.initiative_wakes AS w'
    ' (initiative_id, organization_id, due_at, reasons)'
    " SELECT %(initiative)s, %(org)s, now() + interval '5 minutes',"
    ' jsonb_build_array(%(reason)s::text) FROM tickets.pm_agents AS p'
    ' WHERE p.organization_id = %(org)s AND p.enabled'
    ' ON CONFLICT (initiative_id) DO UPDATE'
    ' SET reasons = w.reasons || excluded.reasons'
    ' WHERE NOT w.reasons @> excluded.reasons'
    ' AND jsonb_array_length(w.reasons) < %(most)s'
)


def wakes(event_type: str, payload: typing.Mapping[str, object]) -> bool:
    """Whether a ticket event of this type wakes the PM agent."""
    if event_type == 'state.changed':
        return payload.get('to') == 'closed'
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
            'most': MAX_REASONS,
        },
    )
