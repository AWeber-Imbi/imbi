"""Ticket state changed trigger: a ticket that is created or changes
state starts a run.

imbi-api starts the run after the change commits, from its change hook
(:mod:`imbi.api.workflows.ticket_trigger`).
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'ticket_state_changed'

#: The ticket statuses that imbi-api writes, and ``created``, which is
#: the creation of a ticket.
State = typing.Literal[
    'created',
    'held',
    'queued',
    'running',
    'paused',
    'open',
    'in_progress',
    'needs_review',
    'blocked',
    'closed',
]

#: The ticket types. An Agent task step makes ``task`` tickets.
TicketType = typing.Literal['bug', 'task', 'feature']


class Params(pydantic.BaseModel):
    agent_id: str | None = pydantic.Field(
        default=None,
        description='Start a run only for tickets of this agent. Empty '
        'means any agent.',
    )
    states: list[State] = pydantic.Field(
        default=[],
        description='Start a run only for a change to one of these '
        'states. "created" is the creation of a ticket. Empty means '
        'every change.',
    )
    outcomes: list[agent.Outcome] = pydantic.Field(
        default=[],
        description='Start a run for a close, or for a ticket that goes '
        'to its owner for review, only when the agent ended with one of '
        'these outcomes. Changes to other states ignore it. Empty means '
        'any outcome.',
    )
    types: list[TicketType] = pydantic.Field(
        default=[],
        description='Start a run only for tickets of one of these '
        'types. An Agent task step makes "task" tickets, so "bug" and '
        '"feature" leave out the tickets of workflow agents. Empty '
        'means every type.',
    )
    initiatives: agent.Initiatives = []


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: The agent that held the ticket at the change: the agent before a
    #: hand-off to a person. ``None`` on a person ticket.
    agent_id: str | None
    #: ``None`` unless the new state is ``closed``, or ``needs_review``
    #: (the outcome of the agent that the owner reviews).
    outcome: agent.Outcome | None
    #: The reason of ``outcome``. ``None`` when it has none.
    reason: str | None = None
    #: The previous status. ``None`` when the ticket was created.
    from_state: str | None
    #: The new status. On creation, the first status of the ticket.
    to_state: str
    #: How the ticket was made: ``human``, ``schedule``, ``webhook``, a
    #: workflow run, or a parent ticket. ``None`` in a run that started
    #: before it was added.
    origin_kind: str | None = None
    #: The email of the person accountable for the ticket.
    owner: str | None = None
    #: ``agent`` or ``person``: who holds the ticket after the change.
    assignee_kind: str | None = None
    #: The email of the person who holds the ticket. ``None`` when an
    #: agent holds it.
    assignee: str | None = None
    #: ``agent`` or ``person``: who held the ticket before the change.
    #: ``None`` on creation.
    from_assignee_kind: str | None = None
    #: The email of the person, or the id of the agent, that held the
    #: ticket before the change. ``None`` on creation.
    from_assignee: str | None = None
    description: str | None = None


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The run payload tells which tickets changed and how. The
    activator must be able to read tickets.
    """
    return {'ticket:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Ticket state changed',
    description='A ticket that is created or changes state starts a run.',
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'agent_id': 'agent-1',
        'outcome': 'done_acted',
        'reason': 'pr_opened',
        'from_state': 'running',
        'to_state': 'needs_review',
        'origin_kind': 'human',
        'owner': 'person@example.com',
        'assignee_kind': 'person',
        'assignee': 'person@example.com',
        'from_assignee_kind': 'agent',
        'from_assignee': 'agent-1',
        'description': 'Fix the sample bug.',
        **agent.SAMPLE_ATTRIBUTES,
    },
    trigger=True,
    required_permissions=required_permissions,
)
