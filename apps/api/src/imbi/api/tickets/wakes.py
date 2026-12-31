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
        'dependency.added',
        # Imbi saw a merge, a release, a deploy, or a rollback.
        'stage.observed',
        'stage.deploy_failed',
        'stage.check_failed',
    }
)

#: The events that can mean that a ticket is in the wrong stage. Their
#: wake is due after :data:`SOON`.
MOVES = frozenset(
    {
        'turn',
        'check.reported',
        'custom_fields.changed',
        'dependency.added',
        'stage.observed',
        'stage.deploy_failed',
        'stage.check_failed',
    }
)

#: The most reasons that a wake keeps.
MAX_REASONS = 50

#: How long after the first change a wake is due.
DELAY = datetime.timedelta(minutes=5)

#: The same for a change of :data:`MOVES`.
SOON = datetime.timedelta(minutes=1)

# Only for an active initiative of an organization with the PM agent on.
# An initiative that ends has nothing to plan; its row goes with it.
# ponytail: the upsert locks the wake row of the initiative until the
# commit, so changes of one initiative commit one after the other; an
# append-only row for each reason removes that if it matters.
_WAKE: typing.LiteralString = (
    'INSERT INTO tickets.initiative_wakes AS w'
    ' (initiative_id, organization_id, due_at, reasons)'
    ' SELECT %(initiative)s, %(org)s,'
    ' coalesce(%(due)s::timestamptz, now() + %(delay)s),'
    ' jsonb_build_array(%(reason)s::text) FROM tickets.pm_agents AS p'
    ' JOIN tickets.initiatives AS i ON i.id = %(initiative)s'
    " AND i.status = 'active'"
    ' WHERE p.organization_id = %(org)s AND p.enabled'
    ' ON CONFLICT (initiative_id) DO UPDATE'
    ' SET reasons = CASE WHEN w.reasons @> excluded.reasons'
    ' OR jsonb_array_length(w.reasons) >= %(most)s'
    ' THEN w.reasons ELSE w.reasons || excluded.reasons END,'
    # A change brings forward a wake that waits for a later time.
    ' due_at = least(w.due_at, excluded.due_at)'
    ' WHERE (NOT w.reasons @> excluded.reasons'
    ' AND jsonb_array_length(w.reasons) < %(most)s)'
    ' OR excluded.due_at < w.due_at'
)


def _stage(payload: typing.Mapping[str, object], side: str) -> object:
    """The stage in one side of a ``custom_fields.changed`` event."""
    fields = typing.cast(
        'typing.Mapping[str, object]', payload.get(side) or {}
    )
    return fields.get('stage')


def wakes(
    event_type: str,
    payload: typing.Mapping[str, object],
    actor: store.Actor,
) -> bool:
    """Whether a ticket event of this type wakes the PM agent. A change
    that a proposal of the PM agent made does not, except a move to
    another stage: what the new stage waits for can be there already,
    and then no later change wakes it. A turn of an agent does not:
    agents write many, and they are not replies."""
    if event_type == 'custom_fields.changed':
        return _stage(payload, 'from') != _stage(payload, 'to')
    if not actor.wakes_pm:
        return False
    if event_type == 'turn':
        return actor.kind not in ('agent', 'subagent')
    if event_type == 'check.reported':
        # The harness reports the checks of an agent while it works. A
        # check that starts gives the PM agent nothing to act on.
        return (
            actor.channel != 'harness' and payload.get('verdict') != 'pending'
        )
    if event_type == 'state.changed':
        return payload.get('to') == 'closed'
    if event_type == 'request.opened':
        # A question that goes to the PM agent (PRD H3).
        return payload.get('answerer_kind') == 'pm'
    return event_type in EVENTS


def due(event_type: str) -> datetime.datetime | None:
    """When the wake of a ticket event is due. ``None``: after
    :data:`DELAY`."""
    if event_type not in MOVES:
        return None
    return datetime.datetime.now(datetime.UTC) + SOON


async def wake(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    initiative_id: uuid.UUID,
    reason: str,
    due: datetime.datetime | None = None,
) -> None:
    """Add ``reason`` to the wake of the initiative, due at ``due``, or
    in 5 minutes. A reason can make the wake due earlier, never later."""
    await conn.execute(
        _WAKE,
        {
            'initiative': initiative_id,
            'org': organization_id,
            'reason': reason,
            'delay': DELAY,
            'due': due,
            'most': MAX_REASONS,
        },
    )
