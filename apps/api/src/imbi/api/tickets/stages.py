"""The stages of an initiative's process (ADR 0039).

The table is JSON on the initiative: an ordered list of stages, as
``endpoints.initiatives.InitiativeStage`` writes it, with ids for the
agents and the teams. The stage of a ticket is its ``stage`` custom
field. These functions read the table; :class:`.store.TicketStore` moves
the tickets.
"""

import typing
from collections import abc

from imbi.common.workflows.registry import update_ticket

type Row = dict[str, typing.Any]

#: The custom field that holds the stage of a ticket.
FIELD = update_ticket.STAGE_FIELD

#: The most stages of a process.
MAX_STAGES = 30

#: What an agent that approves a stage returns.
DECISION_SCHEMA: Row = {
    'type': 'object',
    'properties': {
        'decision': {
            'type': 'string',
            'enum': ['yes', 'no', 'needs_person'],
            'description': 'needs_person: a person must decide.',
        },
        'reason': {'type': 'string', 'description': 'Why, for the log.'},
    },
    'required': ['decision', 'reason'],
    'additionalProperties': False,
}

Decision = typing.Literal['yes', 'no']


class StageRefused(ValueError):
    """The process of the ticket does not permit the move."""


class GateOpen(StageRefused):
    """The move passes a gate that has no decision."""


class StageUnknown(StageRefused):
    """The process has no such stage."""


def current(task: Row) -> str | None:
    """The stage of a ticket."""
    fields: Row = task.get('custom_fields') or {}
    value = fields.get(FIELD)
    return None if value is None else str(value)


def index(table: abc.Sequence[Row], stage: str | None) -> int:
    """The place of ``stage`` in the table, or -1: a ticket that is not
    in a stage of the table is before the first one."""
    return next((i for i, s in enumerate(table) if s['stage'] == stage), -1)


def split(fields: Row) -> tuple[Row, typing.Any]:
    """The custom fields without the stage, and the stage."""
    rest = {k: v for k, v in fields.items() if k != FIELD}
    return rest, fields.get(FIELD)


def is_gate(stage: Row) -> bool:
    """Whether the stage waits for a decision. A decision with no
    approver is not a gate: the ticket passes it."""
    return stage['exit'] == 'decision' and any(stage['approver'].values())


def passes(stage: Row) -> bool:
    """Whether a ticket goes past the stage at once."""
    return stage['exit'] == 'decision' and not is_gate(stage)


def gate_at(table: abc.Sequence[Row], stage: str | None) -> int | None:
    """The place of ``stage`` when it is a gate."""
    at = index(table, stage)
    return at if at >= 0 and is_gate(table[at]) else None


def gate_between(table: abc.Sequence[Row], start: int, end: int) -> str | None:
    """The first gate that a move from the place ``start`` to ``end``
    passes."""
    return next(
        (s['stage'] for s in table[max(start, 0) : end] if is_gate(s)), None
    )


def check_move(
    table: abc.Sequence[Row], start: int, end: int, *, person: bool
) -> None:
    """Raise unless a caller can move a ticket from the place ``start``
    to ``end``. A person can move it back, and forward when no gate is
    in the way. Each other caller can only report that the work of the
    stage is finished.

    Raises:
        GateOpen: The move passes a gate.
        StageRefused: The caller is not a person, and the move is not
            the next one.

    """
    if gate := gate_between(table, start, end):
        raise GateOpen(f'stage {gate!r} waits for its approver')
    if not person and not (
        end == start + 1 and (start < 0 or table[start]['exit'] == 'finished')
    ):
        raise StageRefused(
            f'the process does not move the ticket to {table[end]["stage"]!r}'
            ' now'
        )


def nearest(
    old: abc.Sequence[Row], new: abc.Sequence[Row], stage: str | None
) -> int:
    """The place in ``new`` of the nearest stage before ``stage`` in
    ``old`` that ``new`` still has, or the first stage."""
    for before in reversed(old[: max(index(old, stage), 0)]):
        if (found := index(new, before['stage'])) >= 0:
            return found
    return 0
