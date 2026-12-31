"""Update ticket: change the type, the stage, other custom fields,
labels, roles, or due date of a ticket, put it in an initiative, comment
on it, reopen it, hand it to someone, or set the status of a person
ticket.

imbi-api makes each change for the engine
(``POST .../steps/{node_id}/update-ticket``) through the same ticket
writes that people use, so each one writes its event, and a change of
status starts the ``ticket_state_changed`` workflows. The workflow
service account is the actor of each event. A comment of a workflow
starts no ``ticket_commented`` run.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import slack, ticket_state_changed

#: The custom field that holds the delivery stage of a ticket.
STAGE_FIELD = 'stage'

#: The statuses that the step sets on a person ticket.
Status = typing.Literal['open', 'in_progress', 'needs_review']

#: The longest comment or hand-off note, in characters.
MAX_TEXT_LENGTH = 64 * 1024

_Name = typing.Annotated[str, pydantic.StringConstraints(min_length=1)]


class HandOff(pydantic.BaseModel):
    """Who gets the ticket. The first match wins, in the order of the
    fields: ``roles``, ``email``, ``github_login``, ``agent_id``, then
    the owner when ``fallback_owner`` is true, then nobody when
    ``fallback_unassigned`` is true."""

    roles: list[_Name] = pydantic.Field(
        default=[],
        max_length=10,
        description='Role names, in order. The first role that has a '
        'person wins, for example ["tester", "product-owner"].',
    )
    email: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='A person of the organization, when no role has a person.',
    )
    github_login: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='A GitHub login. Imbi finds the person through the '
        'GitHub identity that they connected.',
    )
    agent_id: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='An agent of the organization. Only a person ticket '
        'can go to an agent.',
    )
    fallback_owner: bool = pydantic.Field(
        default=True,
        description='Hand the ticket to its owner when nothing else matches.',
    )
    fallback_unassigned: bool = pydantic.Field(
        default=False,
        description='Leave the ticket unassigned when nothing else '
        'matches. Not with fallback_owner.',
    )
    note: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='Why, for the new assignee.',
    )
    notify: bool = pydantic.Field(
        default=True,
        description='False records on the hand-off that the new assignee '
        'gets no hand-off message, so the workflow can send its own.',
    )

    @pydantic.model_validator(mode='after')
    def _one_fallback(self) -> typing.Self:
        if self.fallback_owner and self.fallback_unassigned:
            raise ValueError(
                'set fallback_owner to false to use fallback_unassigned'
            )
        return self


class Params(pydantic.BaseModel):
    ticket: str = pydantic.Field(
        pattern=slack.TICKET,
        description='The ticket: a short id, for example T-12, or a '
        'reference such as {{ trigger.task_id }}.',
    )
    type: ticket_state_changed.TicketType | None = pydantic.Field(
        default=None,
        description='The new type: bug, task, or feature. The Ticket '
        'blueprints that match the new type check the stage and the '
        'custom fields of the same step.',
    )
    stage: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The new delivery stage: the stage custom field. A '
        'Ticket blueprint must declare it.',
    )
    stage_from: list[str] = pydantic.Field(
        default=[],
        description="Make the step's changes only when the current stage "
        'is one of these. "" matches a ticket with no stage. Empty means '
        'any stage. Otherwise the step changes nothing and takes the '
        'Stage refused port.',
    )
    custom_fields: dict[str, typing.Any] = pydantic.Field(
        default={},
        max_length=20,
        description='Other custom fields to set, {field: value}. A Ticket '
        'blueprint must declare each one. null clears a field. The stage '
        'goes in stage, not here.',
    )
    labels_add: list[_Name] = pydantic.Field(
        default=[], max_length=20, description='Labels to add.'
    )
    labels_remove: list[_Name] = pydantic.Field(
        default=[], max_length=20, description='Labels to remove.'
    )
    roles: dict[str, str | None] = pydantic.Field(
        default={},
        max_length=10,
        description='People in named roles, {role: email}. Merged into '
        'the roles of the ticket. null clears a role.',
    )
    due_date: str | None = pydantic.Field(
        default=None,
        description='The new due date, YYYY-MM-DD. "" clears it.',
    )
    initiative: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The key of the initiative that the ticket joins, or a '
        'reference. Its process puts the ticket in a stage and gives it to '
        'who holds that stage, so set stage and hand_off in a later step. '
        'A ticket in a different initiative stays there, and the step '
        'fails.',
    )
    comment: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='A comment on the ticket.',
    )
    comment_key: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='Skip the comment when the ticket has a comment with '
        'this key. Defaults to a key of the run and the step.',
    )
    reopen: bool = pydantic.Field(
        default=False,
        description='Reopen the ticket when it is closed.',
    )
    hand_off: HandOff | None = pydantic.Field(
        default=None, description='Give the ticket to someone.'
    )
    status: Status | None = pydantic.Field(
        default=None,
        description='The new status of a person ticket, after the other '
        'changes: open, in_progress, or needs_review. An agent ticket, a '
        'closed ticket, or a move that the status does not allow (from '
        'held or blocked) changes nothing and sets status_refused; the '
        'step still takes the Updated port.',
    )

    @pydantic.field_validator('custom_fields')
    @classmethod
    def _no_stage(cls, value: dict[str, typing.Any]) -> dict[str, typing.Any]:
        # The stage has its own guard, stage_from.
        if STAGE_FIELD in value:
            raise ValueError('set the stage with stage, not custom_fields')
        return value

    @pydantic.model_validator(mode='after')
    def _joins_alone(self) -> typing.Self:
        if self.initiative and (self.stage or self.hand_off):
            raise ValueError(
                'set stage and hand_off in a step after the one that sets '
                'initiative'
            )
        return self


class Output(pydantic.BaseModel):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: The ``stage`` custom field after the step.
    stage: str | None = None
    #: The status of the ticket after the step.
    status: str | None = None
    #: The values of the custom fields after the step, ``{field: value}``.
    custom_fields: dict[str, typing.Any] | None = None
    #: The email of the person who holds the ticket. ``None`` when an
    #: agent holds it.
    assignee: str | None = None
    #: ``agent`` or ``person``.
    assignee_kind: str | None = None
    roles: dict[str, str] | None = None
    labels: list[str] | None = None
    #: The key of the initiative of the ticket after the step.
    initiative: str | None = None
    #: The step changed the ticket.
    changed: bool = False
    #: ``None`` when the step has no ``hand_off``. ``False`` when nobody
    #: matched it: the step takes the ``Nobody`` port.
    handed_off: bool | None = None
    #: The current stage is not in ``stage_from``: the step changed
    #: nothing and takes the ``Stage refused`` port.
    stage_refused: bool = False
    #: The ticket refused ``status``: an agent ticket, a closed ticket,
    #: or a move that its status does not allow. The other changes of
    #: the step stand.
    status_refused: bool = False
    #: The code of a write that the ticket refused after an earlier
    #: write of the step changed it. The step fails with it.
    error: str | None = None


def required_permissions(params: dict[str, typing.Any]) -> set[str]:
    """The step changes a ticket of the org. A hand-off to an agent
    also needs ``ticket:create``, as it does for a person."""
    hand_off: typing.Any = params.get('hand_off')
    if isinstance(hand_off, dict) and typing.cast(
        dict[str, typing.Any], hand_off
    ).get('agent_id'):
        return {'ticket:manage', 'ticket:create'}
    return {'ticket:manage'}


STEP = step_type.StepType(
    type='update_ticket',
    category='action',
    label='Update ticket',
    description='Moves a ticket to a stage, changes its custom fields, '
    'labels, roles, or due date, puts it in an initiative, comments on '
    'it, reopens it, hands it off, or sets the status of a person ticket.',
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'stage': 'in_review',
        'status': 'needs_review',
        'custom_fields': {'stage': 'in_review', 'design': 'Sample design.'},
        'assignee': 'person@example.com',
        'assignee_kind': 'person',
        'roles': {'tester': 'person@example.com'},
        'labels': ['sample-label'],
        'initiative': 'SAMPLE',
        'changed': True,
        'handed_off': True,
    },
    ports=('Updated', 'Nobody', 'Not found', 'Stage refused'),
    side_effect=True,
    timeout_seconds=60,
    required_permissions=required_permissions,
)
