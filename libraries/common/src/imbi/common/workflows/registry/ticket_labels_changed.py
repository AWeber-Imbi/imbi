"""Ticket labels changed trigger: a label added to or removed from a
ticket starts a run.

A person, an API caller, or a workflow ``update_ticket`` step can
change the labels. The labels a ticket is made with are no change: the
``created`` state of ``ticket_state_changed`` starts a run on a new
ticket. imbi-api starts the run after the write commits, from its
change hook (:mod:`imbi.api.workflows.ticket_trigger`). One write
starts one run of each matching trigger, whatever the number of labels
it changed.
"""

import typing

import pydantic

from imbi.common import labels
from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'ticket_labels_changed'


class Params(pydantic.BaseModel):
    added: list[str] = pydantic.Field(
        default=[],
        description='Start a run when one of these labels was added.',
    )
    removed: list[str] = pydantic.Field(
        default=[],
        description='Start a run when one of these labels was removed. '
        'With both lists empty, any label change starts a run.',
    )
    initiatives: agent.Initiatives = []

    @pydantic.field_validator('added', 'removed')
    @classmethod
    def _normalize(cls, value: list[str]) -> list[str]:
        """Store the labels as tickets do; a label with no letter or
        digit is refused."""
        found = labels.normalize_labels(value)
        if '' in found:
            raise ValueError('a label needs a letter or a digit')
        return found


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: Every label that the write added.
    added: list[str]
    #: Every label that the write removed.
    removed: list[str]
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
    """The run payload holds the ticket. The activator must be able to
    read tickets."""
    return {'ticket:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Ticket labels changed',
    description='A label added to or removed from a ticket starts a run.',
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'added': ['ticket-flow'],
        'removed': [],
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
