"""Ticket commented trigger: a person's comment on a ticket starts a
run.

A comment is a reply that a person writes on a ticket, in the UI, in
Slack, or through the API. Comments of agents, workflows, and the
system do not start a run. imbi-api starts the run after the comment
commits, from its change hook
(:mod:`imbi.api.workflows.ticket_trigger`).
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'ticket_commented'

#: The ticket statuses that a comment can find.
Status = typing.Literal[
    'held',
    'queued',
    'running',
    'paused',
    'open',
    'in_progress',
    'needs_review',
    'blocked',
]


class Params(pydantic.BaseModel):
    states: list[Status] = pydantic.Field(
        default=[],
        description='Start a run only for a comment on a ticket in one of '
        'these statuses. Empty means any status. Leave out "running" to '
        'let the agent of a running ticket read the comment itself.',
    )
    initiatives: agent.Initiatives = []


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: The text of the comment.
    comment: str
    #: The email of the person who wrote the comment.
    author: str
    #: ``web``, ``slack``, ``mcp``, or ``api``.
    channel: str
    #: The sequence number of the comment in the ticket's log.
    seq: int
    #: The status of the ticket when the comment was written.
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
    """The run payload holds the comment. The activator must be able to
    read tickets."""
    return {'ticket:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Ticket commented',
    description="A person's comment on a ticket starts a run.",
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'comment': 'Looks good, go ahead.',
        'author': 'person@example.com',
        'channel': 'web',
        'seq': 42,
        'status': 'needs_review',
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
