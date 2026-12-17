"""Create ticket: make a ticket, so that a schedule or webhook run can
start work that has a lifecycle.

imbi-api makes the ticket for the engine
(``POST .../steps/{node_id}/create-ticket``) through the same ticket
write that people use, with the workflow service account as the actor.
The ticket keeps the origin of the run, so a webhook ticket stays
untrusted and a ticket-started chain keeps its depth. It is not the
ticket of a step: the run does not cancel it when it ends, and an agent
that finishes it hands it back to its owner for review. A later
``agent`` step can work under it with ``parent_ticket``.
"""

import typing

import pydantic

from imbi.common.workflows import graph, step_type
from imbi.common.workflows.registry import agent, slack

#: An email address, or one plain reference. A rendered reference that
#: is not an email address fails the step with ``invalid_params``.
USER = rf'^(?:[^@\s{{}}]+@[^@\s{{}}]+|{graph.REFERENCE})$'

#: A date, ``YYYY-MM-DD``, or one plain reference.
DATE = rf'^(?:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|{graph.REFERENCE})$'

#: The error codes of a ticket that imbi-api refuses to make. The step
#: takes ``Failed`` with the code in ``error``. Any other error fails
#: the step.
REFUSALS = frozenset(
    {
        'agent_disabled',
        'agent_not_found',
        'assignee_not_member',
        'custom_fields_invalid',
        'initiative_closed',
        'initiative_not_found',
        'invalid_due_date',
        'invalid_params',
        'owner_forbidden',
        'owner_not_member',
        'prerequisite_not_found',
        'project_not_found',
        'role_not_member',
        'team_not_found',
        'task_key_conflict',
    }
)

_Name = typing.Annotated[str, pydantic.StringConstraints(min_length=1)]


class Requirement(pydantic.BaseModel):
    """A prerequisite of the new ticket."""

    ticket: str = pydantic.Field(
        pattern=slack.TICKET,
        description='The short id of the prerequisite, such as T-12, or '
        'a reference.',
    )
    gates: bool = pydantic.Field(
        default=True,
        description='Hold the ticket until the prerequisite closes with a '
        'done outcome. Otherwise the dependency is a link only.',
    )


class Params(pydantic.BaseModel):
    title: str = pydantic.Field(
        min_length=1,
        max_length=200,
        description='The title. Templates are allowed.',
    )
    description: str = pydantic.Field(
        min_length=1,
        description='What the assignee should do. Templates are allowed.',
    )
    type: typing.Literal['bug', 'task', 'feature'] = 'task'
    priority: typing.Literal['low', 'normal', 'high', 'urgent'] = 'normal'
    labels: list[_Name] = pydantic.Field(
        default=[], max_length=20, description='Labels of the ticket.'
    )
    due_date: str | None = pydantic.Field(
        default=None,
        pattern=DATE,
        description='The due date, YYYY-MM-DD, or a reference.',
    )
    owner: str | None = pydantic.Field(
        default=None,
        pattern=USER,
        description='The email of the person accountable for the ticket, '
        'or a reference. A member of the organization. Defaults to the '
        'person who would own an agent step task of the run.',
    )
    project: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='A project of the organization, by id or slug, or a '
        'reference.',
    )
    initiative: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The key of the initiative that the ticket joins, or a '
        'reference. Its roles apply to the roles that the ticket does '
        'not set.',
    )
    roles: dict[str, str] = pydantic.Field(
        default={},
        max_length=10,
        description='People in named roles, {role: email}.',
    )
    assignee: str | None = pydantic.Field(
        default=None,
        pattern=USER,
        description='The person who gets the ticket: an email or a '
        'reference. Defaults to the owner.',
    )
    agent_id: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='An agent of the organization: the step makes an '
        'agent ticket for it. Not with assignee.',
    )
    unassigned: bool = pydantic.Field(
        default=False,
        description='Make a person ticket that nobody has yet. Not with '
        'assignee or agent_id.',
    )
    custom_fields: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict[str, typing.Any],
        description='The values of the custom fields that the Ticket '
        'blueprints define, by field name, such as {"stage": "triage"}. '
        'Templates are allowed. Each required field with no default '
        'must have a value.',
    )
    requires: list[Requirement] = pydantic.Field(
        default=[],
        max_length=50,
        description='The prerequisites of the ticket. An open gating '
        'prerequisite makes the ticket start held, and an agent ticket '
        'starts when the last one closes with a done outcome.',
    )
    idempotency_key: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='A repeat with this key returns the ticket that the '
        'workflow made with it for the same run origin, also in another '
        'run: the same scheduler task, webhook, or person. Defaults to a '
        'key of the run and the step.',
    )

    @pydantic.model_validator(mode='after')
    def _one_assignee(self) -> typing.Self:
        if self.unassigned and (self.assignee or self.agent_id):
            raise ValueError('set unassigned without assignee or agent_id')
        if self.assignee is not None and self.agent_id is not None:
            raise ValueError('set assignee or agent_id, not both')
        return self


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``. ``None`` when the
    #: step takes ``Failed``.
    task_id: str | None = None
    #: The status of the ticket.
    status: str | None = None
    description: str | None = None
    #: The email of the person accountable for the ticket.
    owner: str | None = None
    #: ``agent`` or ``person``: who holds the ticket.
    assignee_kind: str | None = None
    #: The email of the person who holds the ticket. ``None`` when an
    #: agent holds it.
    assignee: str | None = None
    #: The ``stage`` custom field.
    stage: str | None = None
    #: The code of the refusal, when the step takes ``Failed``: one of
    #: :data:`REFUSALS`.
    error: str | None = None
    message: str | None = None


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The step makes a ticket of the org, for a person or an agent.
    An agent ticket needs no more: the agent step makes one with
    ``ticket:create`` too."""
    return {'ticket:create'}


STEP = step_type.StepType(
    type='create_ticket',
    category='action',
    label='Create ticket',
    description='Makes a ticket for a person or an agent. The ticket '
    'outlives the run.',
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'status': 'open',
        'description': 'Fix the sample bug.',
        'owner': 'person@example.com',
        'assignee_kind': 'person',
        'assignee': 'person@example.com',
        'stage': 'triage',
        'error': None,
        'message': None,
        **agent.SAMPLE_ATTRIBUTES,
    },
    ports=('Created', 'Failed'),
    side_effect=True,
    timeout_seconds=60,
    retries=2,
    required_permissions=required_permissions,
)
