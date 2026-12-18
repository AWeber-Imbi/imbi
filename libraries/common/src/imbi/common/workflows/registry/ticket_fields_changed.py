"""Ticket fields changed trigger: a change of a ticket's custom fields
starts a run.

A person, an API caller, or a workflow ``update_ticket`` step can
change the custom fields. A ticket that is made with custom fields
counts as a change of each of them from ``None``. imbi-api starts the
run after the write commits, from its change hook
(:mod:`imbi.api.workflows.ticket_trigger`). One write starts one run
of each matching trigger, whatever the number of fields it changed.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'ticket_fields_changed'

#: A value that ``to_values`` can name. ``None`` is a cleared field.
Value = str | int | float | bool | None


class Params(pydantic.BaseModel):
    fields: list[str] = pydantic.Field(
        default=[],
        description='Start a run only when one of these custom fields '
        'changed. Empty means any custom field.',
    )
    to_values: list[Value] = pydantic.Field(
        default=[],
        description='Start a run only when a field changed to one of '
        'these values. Empty means any value. null matches a field that '
        'was cleared.',
    )
    initiatives: agent.Initiatives = []


class Change(pydantic.BaseModel):
    """One custom field that the write changed."""

    field: str
    #: The value before the write. ``None`` when the field had none.
    from_: typing.Any = pydantic.Field(default=None, alias='from')
    #: The value after the write. ``None`` when the write cleared it.
    to: typing.Any = None


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: Every custom field that the write changed, by field name.
    changes: list[Change]
    #: The first change that matched the trigger's params.
    field: str
    from_value: typing.Any = None
    to_value: typing.Any = None
    #: The status of the ticket at the write.
    status: str
    #: How the ticket was made: ``human``, ``schedule``, ``webhook``, a
    #: workflow run, or a parent ticket.
    origin_kind: str | None = None
    #: The email of the person accountable for the ticket.
    owner: str | None = None
    #: ``agent`` or ``person``: who holds the ticket.
    assignee_kind: str | None = None
    #: The email of the person who holds the ticket. ``None`` when an
    #: agent holds it.
    assignee: str | None = None
    description: str | None = None


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The run payload holds the values of the fields. The activator
    must be able to read tickets."""
    return {'ticket:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Ticket fields changed',
    description="A change of a ticket's custom fields starts a run.",
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'changes': [
            {'field': 'stage', 'from': 'triage', 'to': 'implementing'}
        ],
        'field': 'stage',
        'from_value': 'triage',
        'to_value': 'implementing',
        'status': 'open',
        'origin_kind': 'human',
        'owner': 'person@example.com',
        'assignee_kind': 'person',
        'assignee': 'person@example.com',
        'description': 'Fix the sample bug.',
        **agent.SAMPLE_ATTRIBUTES,
    },
    trigger=True,
    required_permissions=required_permissions,
)
