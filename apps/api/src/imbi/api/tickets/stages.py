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

#: What Imbi sees that moves a ticket on.
Fact = typing.Literal['pr_ready', 'merged', 'released', 'deployed']

#: The facts that are true for the work of a ticket, by :func:`fact_key`.
#: ``False``: nothing of it is released or deployed there, because its
#: projects are not.
type Facts = abc.Mapping[str, bool]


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


def fact_key(stage: Row) -> str | None:
    """The fact that the stage waits for, such as ``merged`` or
    ``deployed:production``."""
    # ponytail: the slug of the environment, so a stage waits for ever
    # after a rename. Use the id when that occurs.
    if stage['exit'] != 'fact':
        return None
    if stage['fact'] == 'deployed':
        return f'deployed:{stage["environment"]}'
    return str(stage['fact'])


def promotion(table: abc.Sequence[Row], at: int) -> tuple[str, str] | None:
    """The environments that Imbi promotes the work of a ticket in the
    place ``at`` from and to, when the stage promotes: the environment of
    the ``deployed`` stage before it, and its own. ``('', '')`` for a
    stage that waits for ``released``: Imbi cuts the release."""
    if not 0 <= at < len(table) or not table[at].get('promote'):
        return None
    if table[at]['fact'] == 'released':
        return '', ''
    before = (
        str(stage['environment'])
        for stage in reversed(table[:at])
        if stage['exit'] == 'fact' and stage['fact'] == 'deployed'
    )
    source = next(before, None)
    return None if source is None else (source, str(table[at]['environment']))


def build(table: abc.Sequence[Row], at: int) -> int:
    """The stage that builds the work that the stage in the place ``at``
    promotes: the last stage before it that a holder finishes, else the
    first stage. A failed check sends the ticket back to it."""
    return next(
        (i for i in range(at - 1, -1, -1) if table[i]['exit'] == 'finished'),
        0,
    )


def promote_at(
    table: abc.Sequence[Row], environment: str | None = None
) -> int:
    """The place of the stage that promotes a deploy to ``environment``,
    or of the first such stage with ``None``, else -1."""
    return next(
        (
            i
            for i, stage in enumerate(table)
            if stage.get('promote')
            and stage['fact'] == 'deployed'
            and environment in (None, stage['environment'])
        ),
        -1,
    )


def true_keys(facts: Facts) -> list[str]:
    """The facts to keep. One that does not apply is not kept, so it is
    new when it becomes true."""
    return sorted(key for key, value in facts.items() if value)


def seen(table: abc.Sequence[Row], at: int, known: abc.Container[str]) -> bool:
    """Whether a ticket goes past the stage because its fact is already
    true. A ready pull request does not count: the stage can ask for more
    work on it, until it is merged."""
    key = fact_key(table[at])
    return bool(key) and ('merged' if key == 'pr_ready' else key) in known


def follow(
    table: abc.Sequence[Row],
    at: int,
    known: abc.Container[str],
    facts: Facts,
) -> int | None:
    """The stage that the facts put a ticket in that is in the place
    ``at`` (:func:`place`), if they move it. ``known``: the facts that
    were true the last time.

    Only a change moves it. After a no, the pull request is still merged,
    and the ticket must stay where the no sent it. A ready pull request
    does not move a ticket out of an earlier stage. A fact that is only
    true because it does not apply does not move it past a gate."""
    keys = [fact_key(stage) or '' for stage in table]
    if 'merged' in facts:
        for i, key in enumerate(keys[: max(at, 0)]):
            if key.startswith('deployed:') and key in known:
                if key not in facts:
                    return i  # A rollback.
    to, gate = None, False
    for i in range(max(at, 0), len(table)):
        key = keys[i]
        gate = gate or is_gate(table[i])
        if (
            key in facts
            and key not in known
            and (key != 'pr_ready' or i == max(at, 0))
            and (facts[key] or not gate)
        ):
            to, gate = i + 1, False
    return to


def skipped(table: abc.Sequence[Row], task: Row) -> set[int]:
    """The gates that a fact moved the ticket past, and that still have
    an approver."""
    names: list[str] = task['skipped_gates'] or []
    return {at for name in names if (at := gate_at(table, name)) is not None}


def place(table: abc.Sequence[Row], task: Row) -> int:
    """The place of the ticket. At a gate that it skipped, the work is
    done, so it is at the end of the table."""
    at = index(table, current(task))
    return len(table) if at in skipped(table, task) else at


def gate_at(table: abc.Sequence[Row], stage: str | None) -> int | None:
    """The place of ``stage`` when it is a gate."""
    at = index(table, stage)
    return at if at >= 0 and is_gate(table[at]) else None


def covering(table: abc.Sequence[Row], keys: abc.Container[str]) -> list[int]:
    """The gates before the last stage that waits for a fact of ``keys``.
    They cover the action that makes the fact true."""
    end = max(
        (i for i, s in enumerate(table) if (fact_key(s) or '') in keys),
        default=0,
    )
    return [i for i in range(end) if is_gate(table[i])]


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


def check_pm_move(
    table: abc.Sequence[Row],
    start: int,
    end: int,
    known: abc.Container[str],
) -> None:
    """Raise unless the PM agent can move a ticket from the place
    ``start`` to ``end`` (ADR 0040). It can send a ticket back, and move
    it forward past finished work. It cannot answer for an approver, or
    say that a fact is true. ``known``: the facts that are true.

    Raises:
        GateOpen: The move passes a gate.
        StageRefused: The move passes a stage that waits for a fact, or
            goes back to one with no holder whose fact is already true:
            nothing would move the ticket out of it.

    """
    if gate := gate_between(table, start, end):
        raise GateOpen(f'stage {gate!r} waits for its approver')
    for stage in table[max(start, 0) : end]:
        if (fact := fact_key(stage)) is not None:
            raise StageRefused(f'stage {stage["stage"]!r} waits for {fact}')
    if (
        end < start
        and seen(table, end, known)
        and not any(table[end]['holder'].values())
    ):
        raise StageRefused(
            f'stage {table[end]["stage"]!r} waits for a fact that is '
            'already true'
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
