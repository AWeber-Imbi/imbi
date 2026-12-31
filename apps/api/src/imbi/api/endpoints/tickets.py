"""Agent task endpoints (ADR 0020).

An agent task is the durable unit of work of one agent. Its state lives
in the ``tickets`` Postgres schema; the graph holds the agent,
the organization, and the project that a task refers to by id. People
are referred to by email, as everywhere in this API.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``), because task content is sensitive and the
``ticket:*`` permissions are not scoped to an organization. A
caller that is not a member gets ``403 organization_forbidden``: see
:mod:`imbi.api.auth.organizations`. There is no admin bypass.

Nothing runs a task yet. A person can make a task, read it and its
events, and change its control value. When no harness session is open,
a control change also changes the status at once: see
:meth:`imbi.api.tickets.TicketStore.set_control`.
"""

import asyncio
import contextlib
import dataclasses
import datetime
import decimal
import functools
import inspect
import logging
import re
import typing
import urllib.parse
import uuid
from collections import abc

import fastapi
import fastapi.routing
import orjson
import pydantic
from fastapi import utils as fastapi_utils
from pydantic import json_schema

from imbi.api import (
    blueprint_attributes,
    blueprint_sections,
    initiative_facts,
    initiatives,
    storage,
    teams,
    tickets,
    upload_orgs,
)
from imbi.api import models as api_models
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints import _feed, agents, uploads
from imbi.api.endpoints._pagination import (
    build_link_header,
    decode_uuid_cursor,
    encode_cursor,
)
from imbi.api.llm import prompted
from imbi.api.llm.dependencies import InjectAnthropicClient
from imbi.api.tickets import (
    code_channel,
    custom_fields,
    handoffs,
    order,
    owners,
    stages,
)
from imbi.api.tickets.store import (
    MAX_LABEL_LENGTH,
    MAX_PROGRESS_NOTE_LENGTH,
    ActorKind,
    AgentActivity,
    AssigneeKind,
    Channel,
    Control,
    Group,
    GroupBy,
    PersonOutcome,
    Priority,
    ResolvedStatus,
    ReturnStep,
    Status,
    TicketType,
    normalize_label,
    normalize_labels,
    reopens,
    workflow_step_origin,
)
from imbi.common import clickhouse, graph, models
from imbi.common.auth import permissions as common_permissions
from imbi.common.prompts import system as system_prompts
from imbi.common.workflows.registry import get_ticket as get_step
from imbi.common.workflows.registry import report_check as check_step

LOGGER = logging.getLogger(__name__)

#: The origin kind of a task that a person makes with this API.
HUMAN_ORIGIN = 'human'

#: The origin kind of a workflow run that a service account other than
#: Imbi's own services starts (see :func:`task_origin`).
SERVICE_ACCOUNT_ORIGIN = 'service_account'

#: The origin kind of the tasks that each of Imbi's own services makes
#: (see :mod:`imbi.api.auth.internal_services`). Only these service
#: accounts can make a task that a person did not start (CC9).
SERVICE_ORIGINS: dict[
    str, typing.Literal['schedule', 'webhook', 'slack_message']
] = {
    common_permissions.SCHEDULER_ACCOUNT: 'schedule',
    common_permissions.GATEWAY_ACCOUNT: 'webhook',
    common_permissions.SLACKBOT_ACCOUNT: 'slack_message',
}


#: The key shape of the task of a workflow agent step,
#: ``<run_id>:<node_key>``, or ``<run_id>:<node_key>:r<n>`` after an
#: operator retry. Only that step makes it.
_STEP_KEY = re.compile(
    r'^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}:[a-z][a-z0-9_]*'
    r'(:r[0-9]+)?$'
)


def _header(name: str) -> typing.Any:
    """Return an optional request header of at most 200 characters."""
    return fastapi.Header(alias=name, min_length=1, max_length=200)


#: The longest reply or answer, in characters.
MAX_TEXT_LENGTH = 64 * 1024

#: The largest inline event payload, in bytes of JSON.
MAX_PAYLOAD_BYTES = 64 * 1024

#: A constraint or a digest in a resolution.
_Text = typing.Annotated[str, pydantic.StringConstraints(min_length=1)]
_ShortText = typing.Annotated[
    str, pydantic.StringConstraints(min_length=1, max_length=1000)
]
InitiativeKey = typing.Annotated[
    str,
    pydantic.StringConstraints(min_length=1, max_length=1000, to_upper=True),
]


# --- Schemas -----------------------------------------------------------


def _checked(names: list[str]) -> list[str]:
    """Return normalized names, or raise ValueError for an empty or long
    one."""
    for name in names:
        if not name:
            raise ValueError('a label or role has no letter or digit')
        if len(name) > MAX_LABEL_LENGTH:
            raise ValueError(
                f'{name!r} is longer than {MAX_LABEL_LENGTH} characters'
            )
    return names


def label_names(values: list[str]) -> list[str]:
    """Return the normalized labels without repeats, in order."""
    return _checked(normalize_labels(values))


def _roles[V](values: dict[str, V]) -> dict[str, V]:
    """Return the roles with normalized names."""
    names = _checked([normalize_label(k) for k in values])
    if len(set(names)) < len(names):
        raise ValueError('two role names normalize to the same name')
    return dict(zip(names, values.values(), strict=True))


#: Labels: lowercase, with hyphens (``"API "`` is ``api``).
Labels = typing.Annotated[
    list[str],
    pydantic.Field(max_length=20),
    pydantic.AfterValidator(label_names),
]

#: The people in named roles, ``{role: email}``. Role names are
#: normalized as labels are.
Roles = typing.Annotated[
    dict[str, pydantic.EmailStr],
    pydantic.Field(max_length=10),
    pydantic.AfterValidator(_roles),
]

#: Changes to named roles, ``{role: email}``: ``None`` clears a role.
#: Role names are normalized as in ``Roles``.
RoleChanges = typing.Annotated[
    dict[str, pydantic.EmailStr | None],
    pydantic.Field(max_length=10),
    pydantic.AfterValidator(_roles),
]


class TicketRequirement(pydantic.BaseModel):
    """A prerequisite of a new ticket."""

    short_id: str = pydantic.Field(min_length=1, max_length=50)
    gates: bool = pydantic.Field(
        default=False,
        description='Hold the ticket until the prerequisite closes with a '
        '``done_*`` outcome.',
    )


class AgentTaskCreate(pydantic.BaseModel):
    assignee_kind: AssigneeKind = pydantic.Field(
        default='agent',
        description='``agent`` queues the ticket for the agent in '
        '``agent_slug``, or holds it while a gating prerequisite is '
        'open. ``person`` is for a person, or for nobody yet.',
    )
    agent_slug: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The agent of an agent ticket.',
    )
    assignee: pydantic.EmailStr | None = pydantic.Field(
        default=None,
        description='The email of the person of a person ticket. Must be '
        'in the org. ``null`` on a person ticket: nobody has it yet.',
    )
    title: str = pydantic.Field(min_length=1)
    description: str = pydantic.Field(
        min_length=1, description='What the assignee should do.'
    )
    requires: list[TicketRequirement] = pydantic.Field(
        default_factory=list,
        max_length=50,
        description='The prerequisites of the ticket, by short id. An open '
        'gating prerequisite makes the ticket start ``held``.',
    )
    project_ids: list[_ShortText] = pydantic.Field(
        default_factory=list,
        max_length=50,
        description='The projects of the task, by id or slug.',
    )
    budget: decimal.Decimal | None = pydantic.Field(
        default=None,
        ge=0,
        max_digits=14,
        decimal_places=6,
        description=(
            "USD. Defaults to the agent's task_budget. It cannot be more "
            'than that budget.'
        ),
    )
    idempotency_key: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='A repeat with the same key returns the first task.',
    )
    priority: Priority = 'normal'
    type: TicketType = pydantic.Field(
        default='task',
        description='``bug``: something is broken. ``feature``: new or '
        'changed behavior. ``task``: other work, such as a review, '
        'research, or tracking. Workflows can use the type to choose '
        'what they pick up.',
    )
    due_date: datetime.date | None = None
    labels: Labels = pydantic.Field(default_factory=list[str])
    roles: Roles = pydantic.Field(
        default_factory=dict[str, pydantic.EmailStr],
        description='The people in named roles, as {role: email}. Each '
        'must be in the org.',
    )
    team: _ShortText | None = pydantic.Field(
        default=None, description='The slug of a team of the org.'
    )
    initiative: InitiativeKey | None = pydantic.Field(
        default=None,
        description='The key of an initiative of the org. A ticket with '
        'a parent has the initiative of its parent.',
    )
    custom_fields: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict[str, typing.Any],
        description='The values of the custom fields that the Ticket '
        'blueprints of the ticket define (see the tickets schema). '
        'Each required field with no default must have a value.',
    )

    @pydantic.model_validator(mode='before')
    @classmethod
    def _legacy_project_id(cls, data: object) -> object:
        """Read the old ``project_id`` field as a list of one project.

        A client that is not updated yet still sends it. Without this,
        the task would have no project and no error would show.
        """
        if not isinstance(data, dict):
            return data
        fields = dict(typing.cast(dict[str, typing.Any], data))
        if 'project_id' in fields:
            legacy = fields.pop('project_id')
            if 'project_ids' in fields:
                raise ValueError('send project_ids or project_id, not both')
            fields['project_ids'] = [] if legacy is None else [legacy]
        return fields

    @pydantic.model_validator(mode='after')
    def _assignee(self) -> typing.Self:
        """An agent ticket names an agent; a person ticket has no
        budget, and names a person or nobody (unassigned)."""
        if self.assignee_kind == 'agent':
            if self.agent_slug is None or self.assignee is not None:
                raise ValueError('an agent ticket needs agent_slug only')
        elif self.agent_slug is not None or self.budget is not None:
            raise ValueError('a person ticket has no agent_slug or budget')
        if len({r.short_id.upper() for r in self.requires}) < len(
            self.requires
        ):
            raise ValueError('requires names a ticket more than once')
        return self


class AgentTaskRetry(pydantic.BaseModel):
    note: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='What the agent should do differently this time.',
    )
    idempotency_key: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='A repeat with the same key returns the first task.',
    )


class AgentTaskReassign(pydantic.BaseModel):
    owner: pydantic.EmailStr = pydantic.Field(
        description='The email of the new owner. Must be in the org.'
    )


class AgentTaskPriority(pydantic.BaseModel):
    priority: Priority


class TicketSlackChannel(pydantic.BaseModel):
    """The Slack code channel of a ticket."""

    channel_id: str = pydantic.Field(
        pattern=r'^[CG][A-Z0-9]+$', description='The Slack channel id.'
    )


class TicketUpdate(pydantic.BaseModel):
    """The fields to change; a field that is not sent stays."""

    #: ``null`` is refused, so the schema leaves it out.
    title: _Text | json_schema.SkipJsonSchema[None] = None
    description: _Text | json_schema.SkipJsonSchema[None] = pydantic.Field(
        default=None, description='What the assignee should do.'
    )
    type: TicketType = 'task'
    #: ``null`` clears the due date.
    due_date: datetime.date | None = None
    labels: Labels = []
    roles: Roles = {}
    #: The slug of a team of the org. ``null`` clears the team.
    team: _ShortText | None = None
    #: The custom fields to change. A field that is not sent stays;
    #: ``null`` clears one field.
    custom_fields: dict[str, typing.Any] = {}

    @pydantic.field_validator('title', 'description')
    @classmethod
    def _not_null(cls, value: str | None) -> str | None:
        """A sent title or description cannot be ``null`` or blank; one
        that is not sent stays. The text keeps its whitespace."""
        if value is None:
            raise ValueError('must be a string')
        return not_blank(value)


def not_blank(value: str) -> str:
    """Refuse a blank ticket text, or one with NUL characters. The text
    keeps its whitespace."""
    if not value.strip():
        raise ValueError('must not be blank')
    if '\x00' in value:
        raise ValueError('must not contain NUL characters')
    return value


class TicketRank(pydantic.BaseModel):
    after: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=50,
        description='The short id of the backlog ticket that this ticket '
        'goes right after. ``null``: first in the backlog.',
    )


class TicketSubjectRequest(pydantic.BaseModel):
    #: Only the first :data:`SUBJECT_INPUT_LENGTH` characters go to the
    #: model, so a pasted document works.
    description: str = pydantic.Field(min_length=1, max_length=1_000_000)


class TicketSubject(pydantic.BaseModel):
    subject: str = pydantic.Field(min_length=1)


class TicketSubjectResponse(TicketSubject):
    #: The model was not called or failed; ``subject`` is the first
    #: line of the description.
    degraded: bool


class TicketSchemaResponse(pydantic.BaseModel):
    """The custom fields of a ticket, by blueprint."""

    sections: list[blueprint_sections.BlueprintSection]
    #: The custom fields of every ``Ticket`` blueprint that the ticket
    #: list can filter on (``filter``), whatever the ticket.
    filterable: list[blueprint_attributes.FilterableAttribute]


#: The custom field filters of the ticket list.
CustomFieldFilters = typing.Annotated[
    list[str] | None,
    fastapi.Query(
        alias='filter',
        description='Filter tickets by custom field, as '
        '``field:op[:value]`` (repeatable; combined with AND). '
        'Operators: eq, ne, in, not_in (comma-separated values), '
        'exists, not_exists. ne/not_in exclude tickets where the field '
        'is unset. Example: severity:in:sev1,sev2',
    ),
]


class TicketLabelCount(pydantic.BaseModel):
    name: str
    #: The number of tickets in the org with the label.
    count: int


class AgentTaskOrigin(pydantic.BaseModel):
    """What started a task. It does not change.

    A ``schedule`` origin also has ``scheduled_task_id``. A ``webhook``
    origin also has ``webhook_id`` and ``delivery_id``. A
    ``ticket_state_changed``, ``ticket_commented``,
    ``ticket_fields_changed``, or ``ticket_labels_changed`` origin is a
    workflow run that a ticket change, comment, custom field change, or
    label change started; it also has ``task_id``. A
    ``deployment_recorded`` origin is a workflow run that a finished
    deployment started; it also has ``deployment_id``. A
    ``release_recorded`` origin is a workflow run that a release of a
    releasable project started; it also has ``project_id`` and ``tag``. A
    ``slack_message`` origin is a workflow run that a Slack message
    started, and a ``slack_reaction`` origin is one that a reaction to
    a Slack message started; both also have ``channel`` and ``ts``. A
    ``workflow`` origin is a workflow run that a ``run_workflow`` step
    of another run started; it also has ``parent_run_id``. A
    ``swarm_run`` origin is a swarm run (ADR 0029); it also has
    ``task_kind`` (``swarm_planner`` or ``swarm``), ``swarm_run_id``,
    and ``accountable``.
    """

    model_config = pydantic.ConfigDict(extra='allow')

    #: ``ticket`` is the ADR 0028 name of ``task``. Release B writes
    #: the new name; rows of older releases have the old one (see
    #: :data:`imbi.api.tickets.store.CHILD_ORIGIN_KINDS`).
    #: ``task_completed`` and ``ticket_closed`` are the retired
    #: closed-ticket trigger kinds (ADR 0028). No code writes them now,
    #: but tickets from their runs keep them.
    kind: typing.Literal[
        'human',
        'schedule',
        'webhook',
        'task',
        'ticket',
        'ticket_state_changed',
        'ticket_commented',
        'ticket_fields_changed',
        'ticket_labels_changed',
        'deployment_recorded',
        'release_recorded',
        'slack_message',
        'slack_reaction',
        'service_account',
        'workflow',
        'swarm_run',
        'task_completed',
        'ticket_closed',
        # A proposal of the PM agent made it (ADR 0040).
        'pm_agent',
        'pm_analysis',
        # The review agent of a stage that promotes (ADR 0039).
        'promotion_review',
    ]
    #: The email of the person, for a ``human`` origin.
    user: str | None = None


#: The most UTF-8 bytes in a link URL. The URL is in the primary key
#: of ``ticket_links``, and a btree entry must stay below about 2.7 KB.
MAX_LINK_URL_BYTES = 2048


def _link_url(url: str) -> str:
    """Return ``url`` unchanged when it has a host and fits the index."""
    if not urllib.parse.urlsplit(url).hostname:
        raise ValueError('the URL has no host')
    if len(url.encode()) > MAX_LINK_URL_BYTES:
        raise ValueError(f'the URL is longer than {MAX_LINK_URL_BYTES} bytes')
    return url


#: An ``http`` or ``https`` URL, as given: a delete names it the same way.
LinkUrl = typing.Annotated[
    str,
    pydantic.StringConstraints(
        strip_whitespace=True, max_length=2048, pattern=r'^https?://\S+$'
    ),
    pydantic.AfterValidator(_link_url),
]


class TicketLinkSet(pydantic.BaseModel):
    """A link to add to a ticket."""

    url: LinkUrl
    title: (
        typing.Annotated[
            str,
            pydantic.StringConstraints(
                strip_whitespace=True, min_length=1, max_length=200
            ),
        ]
        | None
    ) = None
    kind: tickets.LinkKind = 'reference'


class TicketLink(pydantic.BaseModel):
    url: str
    title: str | None = None
    kind: tickets.LinkKind
    added_by_kind: str
    added_by: str
    added_at: datetime.datetime
    #: The short id of the descendant that the link comes from, or
    #: ``None`` for the ticket's own link. Only an own link can be
    #: removed.
    via: str | None = None


class ListedTicketLink(TicketLink):
    #: The state of a pull request, or ``None`` for a reference and for
    #: a pull request that Imbi has no record of.
    state: get_step.PullRequestState | None = None


class TicketAttachment(pydantic.BaseModel):
    """A file that is attached to a ticket."""

    id: str
    filename: str
    content_type: str
    size: int
    uploaded_by: str
    created_at: datetime.datetime


class TaskProject(pydantic.BaseModel):
    project_id: str
    project_slug: str


class TicketTeam(pydantic.BaseModel):
    """The team of a ticket, read from the graph."""

    id: str
    slug: str
    name: str


#: The fields of a ticket response that come from its initiative.
INITIATIVE_FIELDS = ('initiative', 'process_stage', 'skipped_gates')


def hide_initiative[T: dict[str, typing.Any] | pydantic.BaseModel](
    ticket: T,
) -> T:
    """Return the ticket row or response with ``None`` in the fields
    that come from its initiative, for a caller without
    ``initiative:read`` (PRD I2)."""
    if isinstance(ticket, pydantic.BaseModel):
        names = type(ticket).model_fields
        return ticket.model_copy(
            update={n: None for n in INITIATIVE_FIELDS if n in names}
        )
    return typing.cast(
        T, {**ticket, **{n: None for n in INITIATIVE_FIELDS if n in ticket}}
    )


class TicketInitiative(pydantic.BaseModel):
    key: str
    name: str
    #: The people in the roles of the initiative. They have the roles of
    #: the ticket that ``roles`` of the ticket does not set.
    roles: dict[str, str] = {}
    status: initiatives.Status


class AgentTaskResponse(pydantic.BaseModel):
    id: uuid.UUID
    short_id: str
    #: ``agent``: the agent columns are set. ``person``: ``assignee`` is
    #: set and the agent columns are ``None`` (ADR 0028).
    assignee_kind: AssigneeKind = 'agent'
    assignee: str | None = None
    agent_id: str | None = None
    agent_version: int | None = None
    prompt_version: int | None = None
    #: The version of the organization's agent platform configuration
    #: when the task was made. ``None``: the defaults apply.
    platform_config_version: int | None = None
    service_account_id: str | None = None
    #: The projects of the task, oldest first. Each slug is the slug
    #: when the project was associated.
    projects: list[TaskProject]
    title: str
    description: str
    origin: AgentTaskOrigin
    idempotency_key: str | None = None
    owner: str
    budget: decimal.Decimal | None = None
    status: Status
    control: Control
    priority: Priority = 'normal'
    type: TicketType = 'task'
    due_date: datetime.date | None = None
    labels: list[str] = []
    roles: dict[str, str] = {}
    team: TicketTeam | None = None
    #: The initiative of the ticket. ``None``: no initiative.
    initiative: TicketInitiative | None = None
    #: The values of the custom fields, also of the fields that the
    #: blueprints of the ticket do not declare now (a client hides them).
    custom_fields: dict[str, typing.Any] = {}
    #: The place in the backlog, lower first. ``None``: not ranked.
    backlog_rank: float | None = None
    #: The step of the owner when the ticket returns to them; see
    #: ``TicketHandOff.return_step``.
    return_step: ReturnStep | None = None
    #: A short note of the progress of a person ticket.
    progress_note: str | None = None
    phase: str | None = None
    outcome: str | None = None
    outcome_reason: str | None = None
    cost_total: decimal.Decimal
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    cache_write_tokens: int
    #: The ``seq`` of the newest event.
    last_seq: int
    created_at: datetime.datetime
    updated_at: datetime.datetime
    closed_at: datetime.datetime | None = None
    log_archived_at: datetime.datetime | None = None
    #: The Slack code channel of the ticket. ``None``: no code channel.
    slack_channel_id: str | None = None
    #: The id of the root task of the chain (ADR 0022).
    chain_id: uuid.UUID | None = None
    #: When a person marked the closed task as needing no more
    #: attention, and who.
    acknowledged_at: datetime.datetime | None = None
    acknowledged_by: str | None = None
    #: The JSON Schema of the structured output that the agent must
    #: return, and the output that it returned.
    output_schema: dict[str, typing.Any] | None = None
    structured_output: dict[str, typing.Any] | None = None

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def can_reopen(self) -> bool:
        """``False``: the ticket never reopens (a swarm run ticket)."""
        return reopens(self.origin.kind)


class HighlightPart(pydantic.BaseModel):
    text: str
    match: bool


class TaskHighlight(pydantic.BaseModel):
    """A field of a task that the text query matched."""

    field: typing.Literal['agent', 'project', 'short_id', 'title']
    #: The id of the agent or project, for those fields.
    id: str | None = None
    #: The whole value of the field, in order, split around each match.
    parts: list[HighlightPart]


class TicketUnitItem(pydantic.BaseModel):
    """A ticket of a unit of work, in the row of the unit."""

    short_id: str
    title: str
    status: Status
    outcome: str | None = None
    outcome_reason: str | None = None
    agent_id: str | None = None
    assignee: str | None = None
    #: The workflow step that made the ticket.
    node_key: str | None = None
    parent_short_id: str | None = None
    #: The parent of the ticket is in the unit too.
    nested: bool = False
    created_at: datetime.datetime
    closed_at: datetime.datetime | None = None
    cost_total: decimal.Decimal


class TicketUnit(pydantic.BaseModel):
    """A unit of work: the tickets of one workflow run and their
    descendants, or a ticket without a run and its descendants."""

    #: ``run:<run id>`` or ``ticket:<root ticket id>``.
    key: str
    run_id: str | None = None
    workflow_slug: str | None = None
    workflow_name: str | None = None
    #: What the run is about, from its payload (a Jira key, say).
    subject: str | None = None
    #: The number of tickets in the unit, and of those whose parent is
    #: in the unit too.
    tickets: int
    children: int
    cost_total: decimal.Decimal
    #: The newest ``updated_at`` of its tickets.
    last_activity_at: datetime.datetime
    #: The tickets, oldest first, at most 100.
    items: list[TicketUnitItem]
    #: The unit has more tickets than ``items``.
    truncated: bool = False


class TicketWorkflowRun(pydantic.BaseModel):
    """The workflow run that made a ticket."""

    id: uuid.UUID
    workflow_slug: str
    workflow_name: str


class AgentTaskDetail(AgentTaskResponse):
    #: What the agent does now; ``null`` for a person ticket or a
    #: ticket that is not active.
    agent_activity: AgentActivity | None = None
    #: The run whose agent or ``create_ticket`` step made the ticket.
    #: Only the route of one ticket sets it.
    workflow_run: TicketWorkflowRun | None = None
    #: The gates of its process that a fact moved it past. It gets their
    #: decisions before it closes (ADR 0039).
    skipped_gates: list[str] | None = None


class AgentTaskListItem(AgentTaskDetail):
    #: The short id of the parent of the task. ``None``: no parent, or a
    #: ``group_by=run`` row.
    parent_short_id: str | None = None
    #: When the oldest open request opened, for a task that waits on a
    #: person; ``null`` when the task is closed or has none open.
    blocked_since: datetime.datetime | None = None
    #: When the open session of a ``running`` task opened; ``null`` when
    #: the task is not ``running`` or has no open session.
    run_started_at: datetime.datetime | None = None
    #: What ``q`` matched; empty without ``q``.
    highlights: list[TaskHighlight] = pydantic.Field(default_factory=list)
    #: The icon of each project of the task that has one, by project id:
    #: the project's own icon, else the icon of its project type.
    project_icons: dict[str, str] = pydantic.Field(default_factory=dict)
    #: With ``group_by=run``: the unit of work that the row stands for.
    unit: TicketUnit | None = None
    #: The values of the summary fields of the task (custom fields whose
    #: property has ``"x-ui": {"summary": true}``), in blueprint order;
    #: only the fields that have a value.
    summary_fields: list[custom_fields.SummaryField] = pydantic.Field(
        default_factory=list
    )


class AgentTaskCounts(pydantic.BaseModel):
    """The number of tasks in each inbox group. With ``group_by=run``,
    the number of units of work."""

    input: int = 0
    running: int = 0
    paused: int = 0
    queued: int = 0
    closed: int = 0
    #: With ``group_by=run``: the number of tickets in the units.
    tickets: int | None = None


class AgentTaskPosition(pydantic.BaseModel):
    """Where a task is in the task list."""

    group: Group
    #: The index of the task in its group, from 0.
    index: int


class TicketPlace(pydantic.BaseModel):
    """Why a ticket is where it is in the order of work (ADR 0038)."""

    pool: typing.Literal['agents', 'team'] = pydantic.Field(
        description='Who takes the ticket: the agents of the organization, '
        'or the people of its team.'
    )
    position: int = pydantic.Field(
        description='The place in the pool, from 1. A ticket that a runner '
        'has does not count.'
    )
    place: int = pydantic.Field(
        description='The place among the tickets of the same initiative in '
        'the pool, from 1.'
    )
    critical: bool = pydantic.Field(
        description='A Critical ticket goes before the initiatives take '
        'turns, and does not use the share of its initiative.'
    )
    level: models.InitiativeLevel = pydantic.Field(
        description='The level of the initiative, or of the tickets with '
        'no initiative.'
    )
    weight: float
    due_share: float | None = pydantic.Field(
        description='The part of the starts that the initiative must get, '
        'from 0 to 1. ``null``: it has no ticket in the pool that takes a '
        'turn.'
    )
    actual_share: float | None = pydantic.Field(
        description='The part of the starts in the pool for 30 days that the '
        'initiative got. ``null``: the pool started nothing yet.'
    )
    waits_on: list[str] = pydantic.Field(
        description='The short ids of the prerequisites that hold the ticket.'
    )
    backlog_rank: float | None
    rank_placed_by: typing.Literal['person', 'agent'] | None = pydantic.Field(
        description='Who gave the ticket its rank. ``null``: it has no '
        'rank, or nobody placed this ticket itself.'
    )


class WaitingRequest(pydantic.BaseModel):
    """An open request on a ticket of the caller."""

    id: uuid.UUID
    kind: str
    title: str
    opened_at: datetime.datetime
    expires_at: datetime.datetime | None = None
    #: The ticket of the request.
    short_id: str
    ticket_title: str
    #: The agent that opened the request. ``None``: not an agent.
    agent_slug: str | None = None
    agent_name: str | None = None


class WaitingTicket(pydantic.BaseModel):
    """A ticket that waits on the caller."""

    short_id: str
    title: str
    status: Status
    priority: Priority = 'normal'
    assignee_kind: AssigneeKind = 'agent'
    assignee: str | None = None
    agent_id: str | None = None
    owner: str
    due_date: datetime.date | None = None
    #: The place in the backlog, lower first. ``None``: not ranked.
    backlog_rank: float | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    #: For a held ticket: its gating prerequisites that closed with an
    #: outcome that does not release it.
    failed: list[str] = pydantic.Field(default_factory=list)


class AgentTaskWaiting(pydantic.BaseModel):
    """What waits on the caller (ADR 0028), for the navigation badge
    and the Waiting on me page."""

    #: The number of items in the three lists.
    count: int
    #: Open requests on the tickets that the caller owns.
    requests: list[WaitingRequest] = pydantic.Field(default_factory=list)
    #: Person tickets assigned to the caller that are not closed.
    assigned: list[WaitingTicket] = pydantic.Field(default_factory=list)
    #: Held tickets of the caller with a gating prerequisite that failed.
    held: list[WaitingTicket] = pydantic.Field(default_factory=list)


class AgentTaskEventResponse(pydantic.BaseModel):
    event_id: uuid.UUID
    seq: int
    type: str
    schema_version: int
    actor_kind: ActorKind
    actor_id: str | None = None
    channel: Channel
    session_id: uuid.UUID | None = None
    at: datetime.datetime
    payload: dict[str, typing.Any]


class TicketFeedEvent(pydantic.BaseModel):
    """One event of the ticket feed of an organization. It has no text
    that a person or an agent wrote; read the ticket for that."""

    event_id: uuid.UUID
    short_id: str
    type: str
    #: The new status, for ``state.changed``.
    status: str | None = None
    actor_kind: ActorKind
    actor_id: str | None = None
    at: datetime.datetime


class RequestResponse(pydantic.BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID | None = None
    kind: str
    status: str
    title: str
    why: str | None = None
    options: list[typing.Any] | None = None
    artifacts: list[typing.Any] | None = None
    artifact_digests: list[str] | None = None
    expires_at: datetime.datetime | None = None
    opened_at: datetime.datetime
    request_key: str | None = None
    #: The email of the person who resolved the request.
    resolved_by: str | None = None
    resolved_at: datetime.datetime | None = None
    #: The answer, constraints, approved digests, and channel (I9).
    resolution: dict[str, typing.Any] | None = None


class AgentTaskRequestResolve(pydantic.BaseModel):
    """How a person resolves a request (I9)."""

    status: ResolvedStatus = pydantic.Field(
        description='``answered`` for feedback; ``approved`` or '
        '``rejected`` for an approval.'
    )
    answer: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='The decision. Required for ``answered``.',
    )
    constraints: list[_ShortText] | None = pydantic.Field(
        default=None,
        max_length=50,
        description='Conditions that the person sets on the resolution.',
    )
    artifact_digests: list[_ShortText] | None = pydantic.Field(
        default=None,
        max_length=100,
        description=(
            'For ``approved``: the digests that the person reviewed. They '
            'must be the digests of the request (I3).'
        ),
    )

    @pydantic.model_validator(mode='after')
    def _check(self) -> typing.Self:
        if self.status == 'answered' and not self.answer:
            raise ValueError('an answer needs answer text')
        if self.status == 'approved' and not self.artifact_digests:
            raise ValueError('an approval needs artifact_digests')
        return self


class AgentTaskRequestResolveResponse(pydantic.BaseModel):
    request: RequestResponse
    task: AgentTaskResponse


class AgentTaskReply(pydantic.BaseModel):
    body: str = pydantic.Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    hold: bool = pydantic.Field(
        default=False,
        description=(
            'Also pause the task (Reply and hold). Refused on a closed ticket.'
        ),
    )
    slack_channel_id: str | None = pydantic.Field(
        default=None,
        pattern=r'^[CG][A-Z0-9]+$',
        description=(
            'The Slack code channel that the reply was written in, so '
            'that the slackbot does not post it there again.'
        ),
    )


class TicketCheckReport(pydantic.BaseModel):
    """A check on the work of a ticket, such as the error rate after a
    deploy (D9). The latest report of each ``name`` counts."""

    name: check_step.Name
    verdict: typing.Literal['pending', 'pass', 'fail', 'warn'] = (
        pydantic.Field(
            description='``pending``: the check started and has no result '
            'yet. It holds the promotions of the ticket. Report the result '
            'under the same name.',
        )
    )
    value: check_step.Value | None = None
    baseline: check_step.Value | None = None
    delta: check_step.Value | None = None
    source: check_step.Source | None = None
    sha: str | None = pydantic.Field(
        default=None,
        pattern=rf'^{check_step.SHA}$',
        description=check_step.SHA_DESCRIPTION,
    )
    environment: str | None = pydantic.Field(
        default=None,
        max_length=200,
        pattern=rf'^{check_step.ENVIRONMENT}$',
        description=check_step.ENVIRONMENT_DESCRIPTION,
    )
    timeout_minutes: check_step.TimeoutMinutes | None = None

    @pydantic.field_validator('sha')
    @classmethod
    def _lower(cls, value: str | None) -> str | None:
        return value and value.lower()

    @pydantic.model_validator(mode='after')
    def _timeout(self) -> typing.Self:
        """Only a pending check waits. A workflow step can take its verdict
        from a reference, so a timeout with a result is not an error."""
        if self.verdict != 'pending':
            self.timeout_minutes = None
        elif self.timeout_minutes is None:
            self.timeout_minutes = check_step.DEFAULT_TIMEOUT_MINUTES
        return self


class RelatedTask(pydantic.BaseModel):
    """The task at the other end of a relation."""

    short_id: str
    title: str
    assignee_kind: AssigneeKind = 'agent'
    assignee: str | None = None
    agent_id: str | None = None
    status: Status
    outcome: str | None = None
    created_at: datetime.datetime
    #: Who linked the tasks, and when. ``null`` for delegation.
    linked_by_kind: ActorKind | None = None
    linked_by: str | None = None
    linked_at: datetime.datetime | None = None
    #: Whether the prerequisite holds the dependent until it closes with
    #: a ``done_*`` outcome (ADR 0028). ``null`` for a parent or child.
    gates: bool | None = None


class TicketTree(pydantic.BaseModel):
    """The tree of a ticket, computed on read (ADR 0028)."""

    root_short_id: str
    root_title: str
    #: The number of tickets in the tree, the root included.
    tickets: int
    #: The number of tickets in the tree that are not closed.
    open: int


class AgentTaskRelations(pydantic.BaseModel):
    """The tasks related to a task.

    ``requires`` are the prerequisites of this task; ``required_by`` are
    the tasks that have this task as a prerequisite. A prerequisite is a
    link only, unless it ``gates``: a gating prerequisite holds the task
    (status ``held``, never claimed) until it closes with a ``done_*``
    outcome. ``parent`` and ``children`` come from the parent of each
    ticket. ``tree`` is the state of the tree of the ticket.
    """

    requires: list[RelatedTask]
    required_by: list[RelatedTask]
    parent: RelatedTask | None = None
    children: list[RelatedTask]
    tree: TicketTree


class TicketDependencySet(pydantic.BaseModel):
    """The kind of a dependency."""

    gates: bool = pydantic.Field(
        default=False,
        description='Hold the ticket until the prerequisite closes with a '
        '``done_*`` outcome. Only a ticket that has not started (``queued`` '
        'or ``held``) can get a gating prerequisite.',
    )


class TicketStatusSet(pydantic.BaseModel):
    """A status change of a person ticket (ADR 0028)."""

    status: typing.Literal[
        'open', 'in_progress', 'needs_review', 'blocked', 'closed'
    ]
    outcome: PersonOutcome | None = pydantic.Field(
        default=None, description='Required to close, else not allowed.'
    )
    reason: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='Why. Required to block.',
    )

    @pydantic.model_validator(mode='after')
    def _fields(self) -> typing.Self:
        if (self.status == 'closed') != (self.outcome is not None):
            raise ValueError('send outcome to close, and only to close')
        if self.status == 'blocked' and self.reason is None:
            raise ValueError('send a reason to block')
        return self


class TicketHandOff(pydantic.BaseModel):
    """The new assignee of a ticket (ADR 0028)."""

    assignee_kind: AssigneeKind
    agent_slug: str | None = pydantic.Field(
        default=None, min_length=1, description='The agent, for an agent.'
    )
    assignee: pydantic.EmailStr | None = pydantic.Field(
        default=None,
        description='The email of the person, for a person. Must be in the '
        'org. ``null`` with the kind person unassigns the ticket.',
    )
    note: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='Why, for the new assignee.',
    )
    return_step: ReturnStep | None = pydantic.Field(
        default=None,
        description='For a person: when that person closes the ticket as '
        'done, it returns to its owner for this step instead of closing.',
    )
    only_unassigned: bool = pydantic.Field(
        default=False,
        description='Refuse with ``ticket_changed`` when the ticket has an '
        'assignee, also for its owner.',
    )

    @pydantic.model_validator(mode='after')
    def _assignee(self) -> typing.Self:
        if self.assignee_kind == 'agent':
            if self.agent_slug is None or self.assignee is not None:
                raise ValueError('send agent_slug only for an agent')
        elif self.agent_slug is not None:
            raise ValueError('send assignee (or null) for a person')
        if self.return_step is not None and self.assignee is None:
            raise ValueError('return_step needs a person assignee')
        return self


class TicketProgressNote(pydantic.BaseModel):
    #: ``null`` clears the note.
    note: str | None = pydantic.Field(
        default=None, min_length=1, max_length=MAX_PROGRESS_NOTE_LENGTH
    )


class TicketReopen(pydantic.BaseModel):
    """A reopen of a closed ticket (ADR 0028)."""

    reason: str = pydantic.Field(
        min_length=1,
        max_length=MAX_TEXT_LENGTH,
        description='Why the ticket reopens.',
    )
    assignee_kind: AssigneeKind | None = pydantic.Field(
        default=None,
        description='Give the ticket a new assignee of this kind. '
        '``null`` keeps the assignee.',
    )
    agent_slug: str | None = pydantic.Field(
        default=None, min_length=1, description='The new agent.'
    )
    assignee: pydantic.EmailStr | None = pydantic.Field(
        default=None,
        description='The email of the new person. Must be in the org.',
    )

    @pydantic.model_validator(mode='after')
    def _assignee(self) -> typing.Self:
        agent = self.agent_slug is not None
        person = self.assignee is not None
        if (agent, person) != (
            self.assignee_kind == 'agent',
            self.assignee_kind == 'person',
        ):
            raise ValueError(
                'send agent_slug with the kind agent, assignee with the '
                'kind person, or neither'
            )
        return self


class TicketParentSet(pydantic.BaseModel):
    """The new parent of a ticket."""

    parent: str | None = pydantic.Field(
        description='The short id of the new parent. ``null`` makes the '
        'ticket a root.'
    )


class TicketStageSet(pydantic.BaseModel):
    """A move of a ticket to another stage of its process."""

    stage: str = pydantic.Field(min_length=1, max_length=50)
    note: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='Why, for the new holder of the ticket.',
    )


class TicketDecision(pydantic.BaseModel):
    """The answer of an approver."""

    stage: str = pydantic.Field(
        min_length=1,
        max_length=50,
        description='The stage that the person decides.',
    )
    decision: stages.Decision
    note: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='Why, for the new holder of the ticket.',
    )


class TicketOverride(pydantic.BaseModel):
    """A yes of an administrator in place of the approver."""

    stage: str = pydantic.Field(min_length=1, max_length=50)
    reason: str = pydantic.Field(min_length=1, max_length=MAX_TEXT_LENGTH)


class TicketInitiativeSet(pydantic.BaseModel):
    """The new initiative of a ticket."""

    initiative: InitiativeKey | None = pydantic.Field(
        description='The key of the initiative. ``null``: no initiative.'
    )


class TicketsInitiativeSet(pydantic.BaseModel):
    """The new initiative of the tickets that the filters find."""

    initiative: InitiativeKey = pydantic.Field(
        description='The key of the initiative.'
    )


class TicketsMoved(pydantic.BaseModel):
    #: The tickets that moved, with the descendants.
    moved: int
    #: The tickets that the filters found and that did not move, because
    #: their parent did not.
    skipped: int


class AssociatedProject(pydantic.BaseModel):
    """A project that a task touches (F13)."""

    project_id: str
    #: The slug now, or the slug when the project was associated if the
    #: project is not available.
    project_slug: str
    name: str | None = None
    #: ``false`` when the project is no longer in the organization.
    available: bool
    added_by_kind: ActorKind | None = None
    added_by: str | None = None
    added_at: datetime.datetime | None = None


# --- Queries -----------------------------------------------------------

#: The agents and projects that the text query of the task list
#: matches by agent name and project slug (O3).
_TEXT_QUERY: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
OPTIONAL MATCH (a:Agent)-[:BELONGS_TO]->(o)
WHERE toLower(a.name) CONTAINS {text}
WITH o, collect(a.id) AS agent_ids, collect(a.name) AS agent_names
OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o)
WHERE toLower(p.slug) CONTAINS {text}
RETURN agent_ids, agent_names, collect(p.id) AS project_ids,
       collect(p.slug) AS project_slugs
"""

_AGENT_QUERY: typing.LiteralString = """
MATCH (a:Agent {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN a
"""

_AGENTS_BY_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent) WHERE a.id IN {ids}
RETURN a.id AS id, a.slug AS slug, a.name AS name
"""

_AGENT_BY_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {slug}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN a
"""

_AGENT_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN a.slug AS slug
"""

_PROJECTS_QUERY: typing.LiteralString = """
MATCH (p:Project)
      -[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE p.id IN {ids} OR p.slug IN {ids}
RETURN p.id AS id, p.slug AS slug, p.name AS name
"""

_ICONS_QUERY: typing.LiteralString = """
MATCH (p:Project)
      -[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE p.id IN {ids}
OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
WITH p, pt
ORDER BY pt.slug
WITH p, collect(pt.icon) AS type_icons
RETURN p.id AS id, p.icon AS icon, type_icons[0] AS type_icon
"""

_WEBHOOK_QUERY: typing.LiteralString = """
MATCH (w:Webhook {{id: {id}}})-[:BELONGS_TO]->(o:Organization)
RETURN o.slug AS org, w.created_by AS created_by
"""

_OWNER_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {owner}}})
      -[:MEMBER_OF]->(:Organization {{slug: {org_slug}}})
RETURN u.is_admin AS is_admin, u.is_active AS is_active
"""

_ACCOUNT_OWNER_QUERY: typing.LiteralString = """
MATCH (s:ServiceAccount {{slug: {owner}}})
      -[:MEMBER_OF]->(:Organization {{slug: {org_slug}}})
RETURN false AS is_admin, s.is_active AS is_active
"""

# --- Helpers -----------------------------------------------------------


def _unprocessable(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=422, detail=detail)


def check_payload_size(
    what: str, payload: typing.Any, limit: int = MAX_PAYLOAD_BYTES
) -> int:
    """Raise 413 when ``payload`` as JSON is larger than ``limit``.

    Return the size in bytes.

    Raises:
        413: ``payload_too_large``.

    """
    size = len(orjson.dumps(payload))
    if size > limit:
        raise fastapi.HTTPException(
            status_code=413,
            detail={
                'error': 'payload_too_large',
                'message': f'{what} is {size} bytes; the limit is {limit}',
            },
        )
    return size


def _person_ticket(short_id: str) -> fastapi.HTTPException:
    """409 for a change that applies only to an agent ticket."""
    return _conflict(
        'person_ticket',
        f'Task {short_id!r} is a person ticket; this applies only to an '
        'agent ticket',
    )


def _invalid(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422, detail={'error': error, 'message': message}
    )


def _conflict(
    error: str, message: str, **extra: typing.Any
) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409,
        detail={'error': error, 'message': message, **extra},
    )


#: The id of the organization in the path. The router also depends on
#: it, so no route can skip the membership check.
OrgId = organizations.MemberOrgId


async def _fetch_agent(
    db: graph.Graph, org_slug: str, slug: str, *, by_id: bool = False
) -> dict[str, typing.Any]:
    """Return the properties of an agent in the org, or raise 422.

    With ``by_id``, ``slug`` is the id of the agent.
    """
    records = await db.execute(
        _AGENT_BY_ID_QUERY if by_id else _AGENT_QUERY,
        {'slug': slug, 'org_slug': org_slug},
        ['a'],
    )
    props: typing.Any = (
        graph.parse_agtype(records[0]['a']) if records else None
    )
    if not isinstance(props, dict):
        raise _unprocessable(f'Agent {slug!r} not found')
    return typing.cast('dict[str, typing.Any]', props)


async def agent_slug(db: graph.Graph, org_slug: str, agent_id: str) -> str:
    """Return the slug of the agent ``agent_id`` of the org, or raise
    422."""
    agent = await _fetch_agent(db, org_slug, agent_id, by_id=True)
    return str(agent['slug'])


def _ids(value: typing.Any) -> list[str]:
    """Return the ids in an agtype list."""
    items = typing.cast('list[typing.Any]', graph.parse_agtype(value) or [])
    return [str(item) for item in items]


def _pairs(ids: typing.Any, values: typing.Any) -> dict[str, str]:
    """Pair two agtype lists that one ``collect`` pass built."""
    keys, names = _ids(ids), _ids(values)
    if len(keys) != len(names):
        return dict.fromkeys(keys, '')
    return dict(zip(keys, names, strict=True))


def _parts(value: str, text: str) -> list[dict[str, typing.Any]]:
    """Split ``value`` around each case-blind match of ``text``."""
    parts: list[dict[str, typing.Any]] = []
    end = 0
    for found in re.finditer(re.escape(text), value, re.IGNORECASE):
        if found.start() > end:
            parts.append({'text': value[end : found.start()], 'match': False})
        parts.append({'text': found.group(), 'match': True})
        end = found.end()
    if parts and end < len(value):
        parts.append({'text': value[end:], 'match': False})
    return parts


def _highlights(
    row: dict[str, typing.Any],
    text: str,
    agents: dict[str, str],
    projects: dict[str, str],
) -> list[dict[str, typing.Any]]:
    """Return each field of the task that ``text`` matched.

    The agent and project values are the current name and slug from
    the graph, which the search matched, not the slug the task stored.
    """
    found: list[dict[str, typing.Any]] = []
    for field in ('short_id', 'title'):
        if parts := _parts(row[field], text):
            found.append({'field': field, 'parts': parts})
    if parts := _parts(agents.get(row['agent_id'], ''), text):
        found.append({'field': 'agent', 'id': row['agent_id'], 'parts': parts})
    for project in _projects_of(row):
        project_id = project['project_id']
        if parts := _parts(projects.get(project_id, ''), text):
            found.append(
                {'field': 'project', 'id': project_id, 'parts': parts}
            )
    return found


def _projects_of(row: dict[str, typing.Any]) -> list[dict[str, str]]:
    return typing.cast('list[dict[str, str]]', row['projects'] or [])


async def _project_icons(
    db: graph.Graph, org_slug: str, rows: list[dict[str, typing.Any]]
) -> dict[str, str]:
    """Return the icon of each project of ``rows`` that has one."""
    ids = sorted(
        {
            project['project_id']
            for row in rows
            for project in _projects_of(row)
        }
    )
    if not ids:
        return {}
    records = await db.execute(
        _ICONS_QUERY,
        {'org_slug': org_slug, 'ids': ids},
        ['id', 'icon', 'type_icon'],
    )
    icons: dict[str, str] = {}
    for record in records:
        icon: typing.Any = graph.parse_agtype(
            record['icon']
        ) or graph.parse_agtype(record['type_icon'])
        if icon:
            icons[str(graph.parse_agtype(record['id']))] = str(icon)
    return icons


def task_budget(
    settings: models.AgentSettings, requested: decimal.Decimal | None
) -> decimal.Decimal | None:
    """Return the budget of a new task, or raise 422.

    The agent's ``task_budget`` is the default. A caller can only make
    the budget lower.
    """
    limit = settings.task_budget
    if requested is None:
        return limit
    if limit is not None and requested > limit:
        raise _unprocessable(
            f'budget {requested} is more than the task budget {limit} of '
            'the agent'
        )
    return requested


class TaskOrigin(typing.NamedTuple):
    """The origin of a new task: its kind, its id, and the record."""

    kind: str
    #: The user id, the scheduler task id, or the webhook id. The
    #: idempotency key is unique per kind and id.
    id: str
    record: dict[str, typing.Any]
    #: For a ``schedule`` origin, the person accountable for the
    #: scheduler task and its org, as the scheduler sends them.
    creator: str | None = None
    org: str | None = None


def task_origin(
    auth: permissions.AuthContext,
    scheduled_task: str | None = None,
    webhook: str | None = None,
    delivery: str | None = None,
    scheduled_by: str | None = None,
    scheduled_org: str | None = None,
    *,
    slack_message: str | None = None,
    slack_reaction: str | None = None,
    service_accounts: bool = False,
) -> TaskOrigin:
    """Return the origin of a new task, from the caller (CC9).

    A person starts a ``human`` task. Only the service account of the
    scheduler makes a ``schedule`` task, and only the service account
    of the gateway makes a ``webhook`` task (:data:`SERVICE_ORIGINS`).
    Each service names its origin in request headers. The scheduler
    also sends the person accountable for its task (who last changed
    it) and its org, which the author of the task cannot change. A
    person cannot name an origin, so a person cannot forge one.

    The service account of the Slack bot starts only workflow runs, with
    a ``slack_message`` or a ``slack_reaction`` origin: each is the
    ``<channel>:<ts>`` of the message. The ticket routes do not take
    them.

    With ``service_accounts``, another service account starts a
    ``service_account`` origin, as a person does: it cannot name an
    origin either.

    Raises:
        403: A person names an origin, or the caller is a service
            account that is not in :data:`SERVICE_ORIGINS` (with
            ``service_accounts``: that names an origin).
        422: A service does not name its origin.

    """
    named = any(
        (
            scheduled_task,
            webhook,
            delivery,
            scheduled_by,
            scheduled_org,
            slack_message,
            slack_reaction,
        )
    )
    if auth.user is not None:
        if named:
            raise _origin_forbidden()
        return TaskOrigin(
            HUMAN_ORIGIN,
            auth.user.id,
            {'kind': HUMAN_ORIGIN, 'user': auth.user.email},
        )
    slug = auth.service_account.slug if auth.service_account else ''
    kind = SERVICE_ORIGINS.get(slug)
    if kind == 'schedule':
        if scheduled_task is None:
            raise _unprocessable('X-Imbi-Scheduled-Task is required')
        return TaskOrigin(
            kind,
            scheduled_task,
            {'kind': kind, 'scheduled_task_id': scheduled_task},
            scheduled_by,
            scheduled_org,
        )
    if kind == 'webhook':
        if webhook is None or delivery is None:
            raise _unprocessable(
                'X-Imbi-Webhook and X-Imbi-Delivery are required'
            )
        return TaskOrigin(
            kind,
            webhook,
            {'kind': kind, 'webhook_id': webhook, 'delivery_id': delivery},
        )
    if kind == 'slack_message':
        message = slack_message or slack_reaction
        if message is None or (slack_message and slack_reaction):
            raise _unprocessable(
                'X-Imbi-Slack-Message or X-Imbi-Slack-Reaction is required'
            )
        slack_kind = 'slack_reaction' if slack_reaction else kind
        channel, _, ts = message.partition(':')
        # The channel is the id, as the webhook is for a delivery.
        return TaskOrigin(
            slack_kind,
            channel,
            {'kind': slack_kind, 'channel': channel, 'ts': ts},
        )
    if service_accounts and slug:
        if named:
            raise _origin_forbidden()
        return TaskOrigin(
            SERVICE_ACCOUNT_ORIGIN,
            slug,
            {'kind': SERVICE_ACCOUNT_ORIGIN, 'service_account': slug},
        )
    raise fastapi.HTTPException(
        403, 'This endpoint requires user authentication'
    )


def _origin_forbidden() -> fastapi.HTTPException:
    return autonomous.forbidden(
        'origin_forbidden',
        "Only Imbi's own services can name the origin of a task.",
    )


def request_actor(auth: permissions.AuthContext) -> tickets.Actor:
    """Return the actor of a request, for the events that it writes.

    A browser session authenticates with a JWT; other callers use an API
    key or client credentials. imbi-slackbot mints its JWTs with a
    ``slack`` channel claim.
    """
    channel: Channel = auth.channel or (
        'web' if auth.auth_method == 'jwt' else 'api'
    )
    if auth.user is not None:
        return tickets.Actor('human', auth.user.email, channel)
    return tickets.Actor('system', auth.principal_name, channel)


async def _get_task(
    store: tickets.TicketStore, org_id: str, short_id: str
) -> dict[str, typing.Any]:
    task = await store.get(org_id, short_id.upper())
    if task is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        )
    return task


_require_read = permissions.require_permission('ticket:read')


async def _readable_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Return the task when the caller can read it.

    The caller needs ``ticket:read``. The service account of the
    task's agent can also read its own task and events without it, so
    its harness can poll the log for human input.

    Raises:
        403: The caller cannot read the task.
        404: No such task.

    """
    if auth.service_account is None:
        await _require_read(auth)
        return await _get_task(store, org_id, short_id)
    task = await _get_task(store, org_id, short_id)
    if auth.service_account.id != task['service_account_id']:
        await _require_read(auth)
    return task


#: The task in the path, after the read check.
ReadableTask = typing.Annotated[
    dict[str, typing.Any], fastapi.Depends(_readable_task)
]


async def _set_control(
    store: tickets.TicketStore,
    org_id: str,
    short_id: str,
    control: Control,
    auth: permissions.AuthContext,
) -> dict[str, typing.Any]:
    try:
        with write_errors(short_id):
            return await store.set_control(
                org_id, short_id.upper(), control, request_actor(auth)
            )
    except tickets.WrongAssigneeKind as e:
        raise _person_ticket(short_id) from e


@contextlib.contextmanager
def process_errors() -> abc.Generator[None]:
    """Map the refusals of the process of a ticket to HTTP errors."""
    try:
        yield
    except stages.StageUnknown as e:
        raise _invalid('stage_unknown', str(e)) from e
    except stages.GateOpen as e:
        raise _conflict('gate_open', str(e)) from e
    except stages.StageRefused as e:
        raise _conflict('stage_refused', str(e)) from e


@contextlib.contextmanager
def write_errors(short_id: str) -> abc.Generator[None]:
    """Map the errors of a change to an agent ticket to HTTP errors."""
    try:
        with process_errors():
            yield
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskClosed as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is closed'
        ) from e
    except tickets.CancelPending as e:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Task {short_id!r} has a cancel that is not done yet',
        ) from e
    except tickets.PlacedByPerson as e:
        raise _conflict(
            'placed_by_person',
            f'A person placed ticket {short_id!r} in the backlog; only a '
            'person can move it',
        ) from e


async def may_create(db: graph.Graph, org_slug: str, owner: str) -> bool:
    """Return whether the owner of a ticket can make agent tasks in the
    org.

    A person must be an active member of the org, and an admin or a
    holder of ``ticket:create``, as for a create of their own. The
    service account of an agent (a slug, not an email) must be an active
    member that holds ``ticket:create``.
    """
    return await _may(db, org_slug, owner, 'ticket:create')


async def owner_or_service_account(
    db: graph.Graph, org_slug: str, person: str | None, agent_id: str | None
) -> str | None:
    """Return the owner of an agent task: the person when they can make
    agent tasks in the org, else the service account of the agent when it
    can, else ``None``."""
    if person and await may_create(db, org_slug, person):
        return person
    if agent_id:
        account = await agents.service_account_slug(db, agent_id)
        if account and await may_create(db, org_slug, account):
            return account
    return None


async def may_read(db: graph.Graph, org_slug: str, email: str) -> bool:
    """Return whether the person can read the tickets of the org: an
    active member who is an admin or holds ``ticket:read``."""
    return await _may(db, org_slug, email, 'ticket:read')


async def account_reads_initiatives(
    db: graph.Graph, org_slug: str, account_slug: str
) -> bool:
    """Whether the service account has ``initiative:read`` in
    ``org_slug``. An agent token has no permissions of its own, so the
    harness reads the role of its account here (PRD I2)."""
    return await _may(db, org_slug, account_slug, 'initiative:read')


async def _may(
    db: graph.Graph, org_slug: str, owner: str, permission: str
) -> bool:
    query: typing.LiteralString = _ACCOUNT_OWNER_QUERY
    label: common_permissions.PrincipalLabel = 'ServiceAccount'
    prop: common_permissions.PrincipalMatchProp = 'slug'
    if owners.is_person(owner):
        query, label, prop = _OWNER_QUERY, 'User', 'email'
    records = await db.execute(
        query,
        {'owner': owner, 'org_slug': org_slug},
        ['is_admin', 'is_active'],
    )
    if not records or graph.parse_agtype(records[0]['is_active']) is False:
        return False
    if graph.parse_agtype(records[0]['is_admin']):
        return True
    return common_permissions.holds(
        permission,
        await common_permissions.load_principal_permissions(
            db, label, prop, owner, org_slug=org_slug
        ),
    )


async def _owner(
    db: graph.Graph,
    org_slug: str,
    auth: permissions.AuthContext,
    origin: TaskOrigin,
) -> str:
    """Return the owner of a new task (F9).

    A person owns the tasks that they make. A ``schedule`` task is owned
    by the person who last changed the scheduler task, and a ``webhook``
    task by the person who last set the rules of the webhook. The
    scheduler task or the webhook must be in the org, and its person
    must be able to make agent tasks in the org. So a person who can
    configure a service cannot use it to make tasks that they could not
    make.

    Raises:
        403: ``origin_forbidden``: the scheduler task or the webhook is
            not in the org. ``owner_forbidden``: no person is recorded,
            or the person cannot make agent tasks in the org.
        422: No such webhook.

    """
    if auth.user is not None:
        return auth.user.email
    if origin.kind == 'schedule':
        org, creator = origin.org, origin.creator
    else:
        records = await db.execute(
            _WEBHOOK_QUERY, {'id': origin.id}, ['org', 'created_by']
        )
        if not records:
            raise _unprocessable(f'Webhook {origin.id!r} not found')
        org = graph.parse_agtype(records[0]['org'])
        creator = graph.parse_agtype(records[0]['created_by'])
    if org != org_slug:
        raise autonomous.forbidden(
            'origin_forbidden',
            f'The {origin.kind} {origin.id!r} is not in organization '
            f'{org_slug!r}.',
        )
    if not creator:
        LOGGER.warning(
            'Refusing a %s task from %r: it records no person who set it',
            origin.kind,
            origin.id,
        )
        raise autonomous.forbidden(
            'owner_forbidden',
            f'The {origin.kind} {origin.id!r} records no person who set it; '
            'edit it to make agent tasks from it.',
        )
    if not await may_create(db, org_slug, str(creator)):
        raise autonomous.forbidden(
            'owner_forbidden',
            f'{creator!r} cannot make agent tasks in organization '
            f'{org_slug!r}.',
        )
    return str(creator)


async def project_slugs(
    db: graph.Graph, org_slug: str, projects: list[str]
) -> list[tuple[str, str]]:
    """Return the ``(id, slug)`` of each project in the org, in the
    order of ``projects`` with no repeats, or raise 422.

    Each entry is a project id or slug. An id wins over a slug, and a
    slug that more than one project in the org has is refused.
    """
    refs = list(dict.fromkeys(projects))
    if not refs:
        return []
    records = await db.execute(
        _PROJECTS_QUERY,
        {'org_slug': org_slug, 'ids': refs},
        ['id', 'slug', 'name'],
    )
    rows = [
        (str(graph.parse_agtype(r['id'])), str(graph.parse_agtype(r['slug'])))
        for r in records
    ]
    found: list[tuple[str, str]] = []
    for ref in refs:
        matches = [row for row in rows if row[0] == ref] or [
            row for row in rows if row[1] == ref
        ]
        if len(matches) > 1:
            raise _unprocessable(f'Project slug {ref!r} is not unique')
        if not matches:
            raise _unprocessable(f'Project {ref!r} not found')
        found.append(matches[0])
    return list(dict.fromkeys(found))


_PROJECT_TYPE_QUERY: typing.LiteralString = """
MATCH (t:ProjectType {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{id: {org}}})
RETURN t.id AS id
"""


async def require_project_type(
    db: graph.Graph, org_id: str, slug: str
) -> None:
    """Raise 422 unless the org has the project type ``slug``."""
    if not await db.execute(
        _PROJECT_TYPE_QUERY, {'slug': slug, 'org': org_id}, ['id']
    ):
        raise _unprocessable(f'Project type {slug!r} is not in the org')


async def team_id(
    db: graph.Graph, org_id: str, slug: str | None
) -> str | None:
    """Return the id of the team ``slug`` of the org, ``None`` for no
    slug, or raise 422 ``team_not_found``."""
    if slug is None:
        return None
    found = await teams.ids_by_slug(db, org_id, [slug])
    if slug not in found:
        raise _invalid('team_not_found', f'Team {slug!r} is not in the org')
    return found[slug]


async def _with_teams(
    db: graph.Graph, rows: list[dict[str, typing.Any]]
) -> list[dict[str, typing.Any]]:
    """Return the ticket rows of one org with ``team`` (``{id, slug,
    name}``) read from the graph by ``team_id``, in one query. A team
    that is gone gives ``None``."""
    if not rows:
        return rows
    found = await teams.by_id(
        db,
        str(rows[0]['organization_id']),
        sorted({r['team_id'] for r in rows if r.get('team_id')}),
    )
    return [{**r, 'team': found.get(r.get('team_id') or '')} for r in rows]


async def _add_teams(db: graph.Graph, result: typing.Any) -> typing.Any:
    """Add ``team`` to the ticket rows of a route result: the result,
    each item of a list result, or ``result['task']``."""
    if isinstance(result, list):
        rows = typing.cast(list[dict[str, typing.Any]], result)
        if rows and 'team_id' in rows[0]:
            return await _with_teams(db, rows)
        return rows
    if isinstance(result, dict):
        row = typing.cast(dict[str, typing.Any], result)
        if 'team_id' in row:
            return (await _with_teams(db, [row]))[0]
        task = row.get('task')
        if isinstance(task, dict) and 'team_id' in task:
            task = typing.cast(dict[str, typing.Any], task)
            return {**row, 'task': (await _with_teams(db, [task]))[0]}
        return row
    return result


#: The ticket events whose payload is a fact about the initiative: its
#: change, and the stages of its process (ADR 0039).
INITIATIVE_EVENTS = frozenset(
    {
        'initiative.changed',
        'stage.check_failed',
        'stage.decided',
        'stage.deploy_failed',
        'stage.observed',
        'stage.promotion',
    }
)


def hide_initiative_events(
    events: list[dict[str, typing.Any]],
) -> list[dict[str, typing.Any]]:
    """Return the ticket events with no fact about an initiative, for a
    caller without ``initiative:read`` (PRD I2). An event of
    :data:`INITIATIVE_EVENTS` gets an empty payload, and
    ``ticket.created`` loses its ``initiative``. A feed row has no
    payload, so it is dropped: its type is the fact."""
    shown: list[dict[str, typing.Any]] = []
    for event in events:
        payload = event.get('payload')
        kept: dict[str, typing.Any] | None = None
        if event['type'] in INITIATIVE_EVENTS:
            if payload is None:
                continue
            kept = {}
        elif event['type'] == 'ticket.created' and isinstance(payload, dict):
            items = typing.cast(dict[str, typing.Any], payload).items()
            kept = {k: v for k, v in items if k != 'initiative'}
        shown.append(event if kept is None else {**event, 'payload': kept})
    return shown


def _without_initiatives(result: typing.Any) -> typing.Any:
    """Apply :func:`hide_initiative` to the ticket rows of a route
    result, in the shapes that :func:`_add_teams` reads."""
    if isinstance(result, list):
        rows = typing.cast(abc.Sequence[typing.Any], result)
        return [
            hide_initiative(typing.cast(dict[str, typing.Any], row))
            if isinstance(row, dict)
            else row
            for row in rows
        ]
    if isinstance(result, dict):
        row = typing.cast(dict[str, typing.Any], result)
        task = row.get('task')
        if isinstance(task, dict):
            task = typing.cast(dict[str, typing.Any], task)
            return {**row, 'task': hide_initiative(task)}
        return hide_initiative(row)
    return result


class _TicketRoute(fastapi.routing.APIRoute):
    """A route that adds ``team`` to the tickets that it returns (see
    :func:`_add_teams`), and that hides their initiative from a caller
    without ``initiative:read`` (see :func:`hide_initiative`).

    A ticket row has only ``team_id``. Each route of
    :data:`tickets_router` is of this class, so a new route cannot
    forget the team or the check. The wrapped endpoint gets two more
    dependencies, the graph and the caller, that the wrapper removes
    before it calls the endpoint.
    """

    def __init__(
        self,
        path: str,
        endpoint: abc.Callable[..., typing.Any],
        **kwargs: typing.Any,
    ) -> None:
        # ``include_router`` makes a new route of this class with the
        # endpoint that is wrapped already.
        if not hasattr(endpoint, 'adds_teams'):
            endpoint = _adds_teams(endpoint)
        super().__init__(path, endpoint, **kwargs)


def _adds_teams(endpoint: abc.Callable[..., typing.Any]) -> typing.Any:
    """Return the endpoint, wrapped for :class:`_TicketRoute`."""

    @functools.wraps(endpoint)
    async def wrapped(**kwargs: typing.Any) -> typing.Any:
        db: graph.Graph = kwargs.pop('ticket_teams_db')
        auth: permissions.AuthContext = kwargs.pop('ticket_caller')
        result = await _add_teams(db, await endpoint(**kwargs))
        if holds(auth, 'initiative:read'):
            return result
        return _without_initiatives(result)

    signature = inspect.signature(endpoint)
    extra = [
        inspect.Parameter(
            'ticket_teams_db',
            inspect.Parameter.KEYWORD_ONLY,
            annotation=graph.Pool,
        ),
        inspect.Parameter(
            'ticket_caller',
            inspect.Parameter.KEYWORD_ONLY,
            annotation=typing.Annotated[
                permissions.AuthContext,
                fastapi.Depends(permissions.get_current_user),
            ],
        ),
    ]
    result: typing.Any = wrapped
    result.__signature__ = signature.replace(
        parameters=[*signature.parameters.values(), *extra]
    )
    result.adds_teams = True
    return result


@contextlib.contextmanager
def initiative_errors() -> abc.Generator[None]:
    """Map the errors of the initiative of a ticket to HTTP errors."""
    try:
        with process_errors():
            yield
    except tickets.InitiativeNotFound as e:
        raise _invalid(
            'initiative_not_found', f'Initiative {str(e)!r} is not in the org'
        ) from e
    except tickets.InitiativeClosed as e:
        raise _conflict(
            'initiative_closed', f'Initiative {str(e)!r} is done or cancelled'
        ) from e
    except tickets.FollowsParent as e:
        raise _conflict(
            'follows_parent',
            f'Task {str(e)!r} has a parent; it has the initiative of its '
            'parent',
        ) from e
    except tickets.TooManyTickets as e:
        raise _invalid(
            'too_many_tickets',
            'The filters find more than '
            f'{tickets.MAX_MOVED} tickets; add a filter',
        ) from e


@contextlib.contextmanager
def relation_errors() -> abc.Generator[None]:
    """Map the errors of a relation change to HTTP errors."""
    try:
        yield
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {str(e)!r} not found'
        ) from e
    except tickets.TaskArchived as e:
        raise _conflict(
            'task_archived', f'The log of {e} is archived; it cannot change'
        ) from e
    except tickets.SelfDependency as e:
        raise _unprocessable(f'Task {str(e)!r} cannot require itself') from e
    except tickets.ParentCycle as e:
        raise _conflict(
            'parent_cycle', f'Task {str(e)!r} cannot be its own ancestor'
        ) from e
    except tickets.GateCycle as e:
        raise _conflict(
            'gate_cycle',
            f'Task {str(e)!r} cannot gate on a ticket that waits on it',
        ) from e
    except tickets.TicketStarted as e:
        raise _conflict(
            'ticket_started',
            f'Task {str(e)!r} has started; a gating prerequisite cannot'
            ' hold it',
        ) from e


#: A caller with ``ticket:read``, with no exception for the service
#: account of the task's agent (see :func:`_readable_task`).
TaskReader = typing.Annotated[
    permissions.AuthContext, fastapi.Depends(_require_read)
]

_require_manage = permissions.require_permission('ticket:manage')
_require_create = permissions.require_permission('ticket:create')

#: A person with ``ticket:manage``. Agents cannot change relations.
ManagingPerson = typing.Annotated[
    permissions.AuthContext, fastapi.Depends(_require_manage)
]


def ticket_operation_id(route: fastapi.routing.APIRoute) -> str:
    """Return the operation id of a route at ``/tickets``: the default
    id, with ``ticket`` for ``agent_task`` in the function name (ADR
    0028).
    """
    name = route.name.replace('agent_task', 'ticket')
    return name + fastapi_utils.generate_unique_id(route)[len(route.name) :]


# --- Endpoints ---------------------------------------------------------

tickets_router = fastapi.APIRouter(
    route_class=_TicketRoute,
    tags=['Agent Tasks'],
)


@tickets_router.post(
    '/',
    status_code=201,
    response_model=AgentTaskResponse,
    responses={
        200: {
            'model': AgentTaskResponse,
            'description': (
                'A task with this idempotency key exists; it is returned '
                'unchanged.'
            ),
        },
    },
)
async def create_agent_task(
    org_slug: str,
    org_id: OrgId,
    data: AgentTaskCreate,
    response: fastapi.Response,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:create')),
    ],
    scheduled_task: typing.Annotated[
        str | None, _header('X-Imbi-Scheduled-Task')
    ] = None,
    webhook: typing.Annotated[str | None, _header('X-Imbi-Webhook')] = None,
    delivery: typing.Annotated[str | None, _header('X-Imbi-Delivery')] = None,
    scheduled_by: typing.Annotated[
        str | None, _header('X-Imbi-Scheduled-Task-Accountable')
    ] = None,
    scheduled_org: typing.Annotated[
        str | None, _header('X-Imbi-Scheduled-Task-Org')
    ] = None,
    idempotency_key: typing.Annotated[
        str | None, _header('Idempotency-Key')
    ] = None,
) -> dict[str, typing.Any]:
    """Make a ticket for a person, for an agent, or for nobody yet
    (ADR 0028).

    Name an agent only when the user asks for that agent, or when your
    instructions say to. Otherwise set ``assignee_kind`` to ``person``,
    with no ``assignee`` if nobody has the work yet. The agent takes an
    agent ticket from the queue with no further step from a person, and
    workflows that pick up new tickets can skip it.

    An agent ticket starts ``queued`` and a person ticket ``open``; an
    open gating prerequisite in ``requires`` makes it start ``held``.
    A person owns the tasks that they make. The scheduler and the
    gateway also make tasks, with a ``schedule`` or a ``webhook``
    origin that they name in headers (see :func:`task_origin`). The
    person who last set the scheduler task or the webhook owns such a task
    (see :func:`_owner`). The task records the agent version and the
    prompt version that the agent has now. A repeat with the same
    idempotency key (``idempotency_key``, else the ``Idempotency-Key``
    header) and the same origin returns the first task with status 200.

    Raises:
        403: The caller is not a person or one of Imbi's own services,
            a person names an origin, the caller is not a member of the
            org, or the origin or its person is not allowed (see
            :func:`_owner`).
        404: No such organization.
        409: The agent is disabled.
        422: The agent, the assignee, or the project is not in the org,
            the budget is more than the agent's task budget, a service
            does not name its origin, the webhook does not exist, a
            prerequisite is not found, the key has the shape of a
            workflow step key (``<uuid>:<node_key>``), ``team`` is
            not a team of the org (``team_not_found``), or a required
            custom field has no value or a custom field is not valid
            (``custom_fields_invalid``, with ``missing`` and
            ``invalid``).

    """
    origin = task_origin(
        auth, scheduled_task, webhook, delivery, scheduled_by, scheduled_org
    )
    return await _create_task(
        db,
        store,
        org_slug,
        org_id,
        data,
        origin,
        data.idempotency_key or idempotency_key,
        response,
        auth,
    )


async def _keyed_task(
    store: tickets.TicketStore,
    org_id: str,
    origin: TaskOrigin,
    key: str | None,
    response: fastapi.Response,
) -> dict[str, typing.Any] | None:
    """Return the task that has ``key``, and set status 200, if it exists."""
    if key is None:
        return None
    if _STEP_KEY.match(key):
        raise _unprocessable(
            'The idempotency key has the shape of a workflow step key'
        )
    existing = await store.find_by_idempotency_key(
        org_id, origin.kind, origin.id, key
    )
    if existing is not None:
        response.status_code = 200
    return existing


async def _create_task(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    data: AgentTaskCreate,
    origin: TaskOrigin,
    key: str | None,
    response: fastapi.Response,
    auth: permissions.AuthContext,
) -> dict[str, typing.Any]:
    """Make a task, or return the task that has ``key`` with status 200."""
    existing = await _keyed_task(store, org_id, origin, key, response)
    if existing is not None:
        return existing
    owner = await _owner(db, org_slug, auth, origin)
    task, created = await make_task(
        db,
        store,
        org_slug,
        org_id,
        data,
        origin,
        key,
        owner,
        request_actor(auth),
    )
    if not created:
        response.status_code = 200
    return task


async def person_assignee(
    db: graph.Graph, org_slug: str, email: str | None
) -> tickets.HandOff:
    """Return a person as an assignee, or raise 422. ``None``: nobody,
    an unassigned person ticket.

    Raises:
        422: The person is not a member of the org.

    """
    if email is None:
        return tickets.HandOff('person')
    await organizations.require_members(db, org_slug, {email})
    return tickets.HandOff('person', assignee=email)


async def agent_assignee(
    db: graph.Graph,
    org_slug: str,
    slug: str,
    budget: decimal.Decimal | None = None,
    *,
    by_id: bool = False,
) -> tickets.HandOff:
    """Return an agent as an assignee: its service account, the agent
    and prompt versions that it has now, and the budget (see
    :func:`task_budget`). With ``by_id``, ``slug`` is the agent id.

    Raises:
        409: The agent is disabled.
        422: The agent is not in the org, or the budget is more than the
            agent's task budget.

    """
    agent = await _fetch_agent(db, org_slug, slug, by_id=by_id)
    if not agent.get('enabled', True):
        raise fastapi.HTTPException(
            status_code=409, detail=f'Agent {slug!r} is disabled'
        )
    raw_settings: typing.Any = agent.get('settings') or {}
    settings = (
        models.AgentSettings.model_validate_json(raw_settings)
        if isinstance(raw_settings, str)
        else models.AgentSettings.model_validate(raw_settings)
    )
    budget = task_budget(settings, budget)
    agent_id = str(agent['id'])
    return tickets.HandOff(
        'agent',
        agent_id=agent_id,
        agent_version=int(agent.get('version') or 1),
        prompt_version=agent.get('prompt_version'),
        service_account_id=await agents.ensure_service_account(
            db, agent_id, str(agent.get('name', slug))
        ),
        budget=budget,
    )


async def make_task(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    data: AgentTaskCreate,
    origin: TaskOrigin,
    key: str | None,
    owner: str,
    actor: tickets.Actor,
    output_schema: dict[str, typing.Any] | None = None,
    parent: str | None = None,
    *,
    hidden: bool = False,
) -> tuple[dict[str, typing.Any], bool]:
    """Make a ticket. An agent ticket gets the agent and prompt
    versions that the agent has now.

    Return the task, and ``False`` when a task with the key exists.
    ``output_schema`` is the JSON Schema of the structured output that
    the agent must return. ``parent`` is the short id of the parent of
    the ticket (see :attr:`tickets.NewTask.parent`). ``hidden``: see
    :attr:`tickets.NewTask.hidden`.

    Raises:
        409: The agent is disabled, or the initiative is done or
            cancelled (``initiative_closed``).
        422: The agent, the assignee, or the project is not in the org,
            the budget is more than the agent's task budget, or a
            prerequisite is not found, or the initiative is not in the
            org (``initiative_not_found``).
        tickets.ParentNotFound: ``parent`` is not in the org.

    """
    initiative, has_process = await store.initiative_for_new(
        org_id, initiative=data.initiative, parent=parent
    )
    process = has_process and tickets.follows_process(
        origin.kind, origin.record
    )
    projects, _, team, values = await asyncio.gather(
        project_slugs(db, org_slug, data.project_ids),
        role_members(db, org_slug, data.roles),
        team_id(db, org_id, data.team),
        custom_fields.for_new(
            db,
            data.type,
            data.priority,
            data.labels,
            initiative,
            data.custom_fields,
            process=process,
        ),
    )
    if data.assignee_kind == 'person':
        assignee = await person_assignee(db, org_slug, data.assignee)
    else:
        assignee = await agent_assignee(
            db, org_slug, data.agent_slug or '', data.budget
        )
    budget = assignee.budget
    agent_version = assignee.agent_version
    prompt_version = assignee.prompt_version
    task = tickets.NewTask(
        organization_id=org_id,
        agent_id=assignee.agent_id,
        agent_version=agent_version,
        prompt_version=prompt_version,
        service_account_id=assignee.service_account_id,
        projects=projects,
        title=data.title,
        description=data.description,
        origin_kind=origin.kind,
        origin_id=origin.id,
        origin=origin.record,
        idempotency_key=key,
        owner=owner,
        budget=budget,
        output_schema=output_schema,
        parent=parent,
        initiative=data.initiative,
        priority=data.priority,
        assignee_kind=data.assignee_kind,
        assignee=data.assignee,
        requires=[(r.short_id.upper(), r.gates) for r in data.requires],
        type=data.type,
        due_date=data.due_date,
        labels=data.labels,
        roles=data.roles,
        team_id=team,
        custom_fields=values,
        hidden=hidden,
    )
    if team is None and data.initiative is None and task.for_people:
        task = dataclasses.replace(
            task,
            project_team_id=await teams.only_owner(
                db, org_id, [id_ for id_, _ in projects]
            ),
        )
    try:
        with initiative_errors():
            return await store.create(
                task,
                actor,
                {
                    'title': data.title,
                    'description': data.description,
                    'origin': origin.record,
                    'budget': None if budget is None else str(budget),
                    'agent_version': agent_version,
                    'prompt_version': prompt_version,
                    'priority': data.priority,
                    'assignee_kind': data.assignee_kind,
                    'assignee': data.assignee,
                    'type': data.type,
                    'due_date': data.due_date and data.due_date.isoformat(),
                    'labels': data.labels,
                    'roles': data.roles,
                    'team_id': team,
                    'custom_fields': values,
                    # Only when set, so the payload of other tickets stays.
                    **({'parent': parent} if parent else {}),
                },
            )
    except tickets.TaskNotFound as e:
        raise _unprocessable(f'Prerequisite {str(e)!r} not found') from e


async def role_members(
    db: graph.Graph,
    org_slug: str,
    roles: dict[str, str],
    known: abc.Mapping[str, str] | None = None,
) -> None:
    """Raise 422 unless each person in ``roles`` is in the org. A role
    that ``known`` gives to the same person is not checked again."""
    known = known or {}
    await organizations.require_members(
        db, org_slug, {e for r, e in roles.items() if known.get(r) != e}
    )


class _Filters(typing.NamedTuple):
    """The filters of the ticket list."""

    #: The filters, for :meth:`tickets.TicketStore.search`.
    search: dict[str, typing.Any]
    #: What the text matches in the graph; see :func:`_text_matches`.
    agents: dict[str, str]
    projects: dict[str, str]


async def _ticket_filters(
    org_slug: str,
    org_id: OrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    status: typing.Annotated[list[Status] | None, fastapi.Query()] = None,
    agent_id: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    worked_by: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    owner: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    assignee: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    label: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    initiative: typing.Annotated[
        list[InitiativeKey] | None,
        fastapi.Query(description='The keys of initiatives.'),
    ] = None,
    team: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    project_id: typing.Annotated[
        list[str] | None,
        fastapi.Query(
            description='The ids of projects the tickets are associated with.'
        ),
    ] = None,
    filters: CustomFieldFilters = None,
    mine: bool = False,
    involved: bool = False,
    handed_off: bool = False,
    swarm_runs: bool = False,
    hidden: typing.Annotated[
        bool,
        fastapi.Query(
            description='Only the hidden tickets of the PM agent (ADR 0040).'
        ),
    ] = False,
    q: str | None = None,
) -> _Filters:
    """Read the filters that the routes on the ticket list share.

    Raises:
        403: ``initiative`` without ``initiative:read``.

    """
    if initiative and not holds(auth, 'initiative:read'):
        raise fastapi.HTTPException(
            status_code=403,
            detail='The initiative filter needs initiative:read',
        )
    text = (q or '').strip().lower()
    (agents, projects), team_ids, custom = await asyncio.gather(
        _text_matches(db, org_slug, text),
        _team_filter(db, org_id, team),
        _custom_filters(db, filters),
    )
    return _Filters(
        {
            'statuses': status,
            'agent_ids': agent_id,
            'worked_by': worked_by,
            'owners': owner,
            'assignees': [
                *(assignee or []),
                *([auth.principal_name] if mine else []),
            ],
            'involved': auth.principal_name if involved else None,
            'handed_off_by': auth.principal_name if handed_off else None,
            'text': text or None,
            'text_agent_ids': list(agents),
            'text_project_ids': list(projects),
            'labels': label,
            'team_ids': team_ids,
            'initiatives': initiative,
            'project_ids': project_id,
            'custom_fields': custom,
            'swarm_runs': swarm_runs,
            'hidden': hidden,
        },
        agents,
        projects,
    )


TicketFilters = typing.Annotated[_Filters, fastapi.Depends(_ticket_filters)]


@tickets_router.get('/', response_model=list[AgentTaskListItem])
async def list_agent_tasks(
    org_slug: str,
    org_id: OrgId,
    request: fastapi.Request,
    response: fastapi.Response,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    filters: TicketFilters,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
    group: Group | None = None,
    offset: typing.Annotated[int, fastapi.Query(ge=0)] = 0,
    group_by: GroupBy | None = None,
) -> list[dict[str, typing.Any]]:
    """List the tasks in an organization, newest first.

    ``q`` matches the title, the short id, the agent name, or the
    project slug, and ``highlights`` says where. ``agent_id``,
    ``worked_by``, ``owner`` and ``assignee`` repeat to match any of
    their values. ``agent_id`` matches the agent a ticket is assigned
    to now; ``worked_by`` also matches the tickets an agent worked in a
    ticket session and then handed off. A session from before the
    session agent was recorded, whose ``session.opened`` event was
    archived and whose ticket was handed off or reopened after it, has
    no agent, so ``worked_by`` can miss that ticket.
    ``assignee`` matches the person who has the ticket: its assignee
    when that is a person, else its owner. ``mine`` adds the caller to
    the assignees. ``involved`` keeps the tickets that the caller owns
    or is the person assignee of. ``handed_off`` keeps the tickets that
    the caller owns and gave to an agent or to a different person. The
    ``Link`` header has the URL of the
    next page. Each task has ``project_icons``, and ``blocked_since``
    when it waits on a person, so a client can sort that queue oldest
    block first (O2). ``status=blocked`` also matches every task that
    waits on a person. ``group`` lists one inbox group in the order of
    the inbox: oldest block first for ``input``, newest close first for
    ``closed``, else newest first; it pages with ``offset``, so a client
    can read any part of it.

    The tickets of swarm runs (origin kind ``swarm_run``) are left out
    unless ``swarm_runs``.

    ``summary_fields`` has the values of the custom fields that the
    matching ``Ticket`` blueprints mark as summary fields
    (``"x-ui": {"summary": true}``).

    ``group_by=run`` lists units of work instead of tickets: the
    tickets of one workflow run and their descendants, or a ticket
    without a run and its descendants. The filters pick the tickets; a
    unit is in the most urgent group of its tickets. Each row is the
    unit's most recently updated ticket in that group, with ``unit``. It
    pages with ``offset``, with or without ``group``.

    Raises:
        400: The cursor is not valid or comes with ``group`` or
            ``group_by``, or ``offset`` comes without ``group`` or
            ``group_by``.
        403: The caller is not a member of the org.
        404: No such organization.

    """
    if cursor is not None and (group is not None or group_by is not None):
        raise fastapi.HTTPException(
            status_code=400, detail='A group pages with offset, not cursor'
        )
    if offset and group is None and group_by is None:
        raise fastapi.HTTPException(
            status_code=400, detail='Only a group pages with offset'
        )
    before = decode_uuid_cursor(cursor)
    rows = await store.search(
        org_id,
        **filters.search,
        group=group,
        before=before,
        offset=offset,
        limit=limit + 1,
        group_by=group_by,
        child_run_subjects=holds(auth, 'memory:read'),
    )
    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        if group is None and group_by is None:
            next_cursor = encode_cursor(
                rows[-1]['created_at'], str(rows[-1]['id'])
            )
    response.headers['Link'] = build_link_header(request, next_cursor)
    icons, summaries = await asyncio.gather(
        _project_icons(db, org_slug, rows), custom_fields.summaries(db)
    )
    return [
        {
            **row,
            'highlights': (
                _highlights(
                    row,
                    filters.search['text'],
                    filters.agents,
                    filters.projects,
                )
                if filters.search['text']
                else []
            ),
            'project_icons': {
                project['project_id']: icons[project['project_id']]
                for project in _projects_of(row)
                if project['project_id'] in icons
            },
            'summary_fields': summaries.of(row),
        }
        for row in rows
    ]


@tickets_router.post('/initiative', response_model=TicketsMoved)
async def add_tickets_to_initiative(
    org_id: OrgId,
    data: TicketsInitiativeSet,
    filters: TicketFilters,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, int]:
    """Move every ticket that the ticket list with the same filters finds
    to an initiative, with its descendants, in one action. A ticket that
    is in a different initiative moves too.

    A ticket with a parent has the initiative of its parent. When its
    parent does not move, it does not move: ``skipped`` counts these.

    Raises:
        400: A custom field filter is not valid.
        403: The caller is not a member of the org.
        404: No such organization.
        409: ``initiative_closed``, or ``gate_open``: a ticket would leave
            a process before its approval, and the caller has no
            ``initiative:process``.
        422: ``initiative_not_found``, ``filter_required`` (no filter
            is given), or ``too_many_tickets``.

    """
    # An unknown team gives no team ids: a filter that finds nothing.
    if filters.search['team_ids'] is None and not any(
        v for k, v in filters.search.items() if k != 'swarm_runs'
    ):
        raise _invalid(
            'filter_required', 'Give a filter; this would move every ticket'
        )
    with initiative_errors():
        moved, skipped = await store.add_to_initiative(
            org_id,
            data.initiative,
            request_actor(auth),
            skip_gates=_skips_gates(auth),
            **filters.search,
        )
    return {'moved': moved, 'skipped': skipped}


@tickets_router.get(
    '/counts',
    response_model=AgentTaskCounts,
    response_model_exclude_none=True,
)
async def count_agent_tasks(
    org_id: OrgId,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    filters: TicketFilters,
    group_by: GroupBy | None = None,
) -> dict[str, int]:
    """Count the tasks in each inbox group that the task list with the
    same filters finds, so a client can size the whole list before it
    reads the tasks. With ``group_by=run``, count the units of work, and
    ``tickets`` is the number of tickets in them.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization.

    """
    return await store.count_groups(
        org_id,
        **filters.search,
        group_by=group_by,
    )


@tickets_router.get('/{short_id}/position', response_model=AgentTaskPosition)
async def get_agent_task_position(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    filters: TicketFilters,
    group_by: GroupBy | None = None,
) -> dict[str, typing.Any]:
    """Find where a task is in the task list with the same filters: its
    inbox group and its index in that group, so a client can scroll to
    it before it reads that part of the list. With ``group_by=run``,
    where the unit of work of the task is.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization, or the filters do not find the task.

    """
    found = await store.position(
        org_id,
        short_id,
        **filters.search,
        group_by=group_by,
    )
    if found is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'{short_id} is not in the list'
        )
    return {'group': found[0], 'index': found[1]}


async def _team_filter(
    db: graph.Graph, org_id: str, slugs: list[str] | None
) -> list[str] | None:
    """Return the team ids of the ``team`` filter of the ticket list.
    An unknown slug matches no team, so the list is empty."""
    if not slugs:
        return None
    return list((await teams.ids_by_slug(db, org_id, slugs)).values())


async def _custom_filters(
    db: graph.Graph, filters: list[str] | None
) -> list[blueprint_attributes.Predicate] | None:
    """Parse the custom field filters of the ticket list, or raise
    400 (see :func:`blueprint_attributes.parse_filters`)."""
    if not filters:
        return None
    return blueprint_attributes.parse_filters(
        filters, await custom_fields.filterable(db)
    )


async def _text_matches(
    db: graph.Graph, org_slug: str, text: str
) -> tuple[dict[str, str], dict[str, str]]:
    """The agents (id to name) and projects (id to slug) of the org that
    ``text`` matches by agent name and project slug.
    """
    if not text:
        return {}, {}
    records = await db.execute(
        _TEXT_QUERY,
        {'org_slug': org_slug, 'text': text},
        ['agent_ids', 'agent_names', 'project_ids', 'project_slugs'],
    )
    if not records:
        return {}, {}
    record = records[0]
    return (
        _pairs(record['agent_ids'], record['agent_names']),
        _pairs(record['project_ids'], record['project_slugs']),
    )


@tickets_router.get('/waiting', response_model=AgentTaskWaiting)
async def count_waiting_agent_tasks(
    org_id: OrgId,
    store: tickets.Store,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    lists: bool = False,
) -> dict[str, typing.Any]:
    """Count, and with ``lists`` list, what waits on the caller (ADR
    0028).

    ``requests`` are the open requests that have not expired on the
    tickets that the caller owns and that are not closed, whatever
    their status: a ticket that is paused with an open request (Reply
    and hold) still waits. ``assigned`` are the person tickets assigned
    to the caller that are not closed. ``held`` are the held tickets
    that the caller owns with a gating prerequisite that closed with an
    outcome that does not release them. ``count`` is the number of
    items. Without ``lists`` (the navigation badge, which polls), only
    ``count`` is sent and the lists are empty. A caller that is not a
    person has none. A request has ``agent_slug`` and ``agent_name``
    of the agent that opened it, or ``None`` when no agent opened it.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization.

    """
    if auth.user is None:
        return {'count': 0}
    found = await store.waiting(org_id, auth.user.email, lists=lists)
    requests = found.get('requests', [])
    ids = list({r['request_agent_id'] for r in requests} - {None})
    if ids:
        records = await db.execute(
            _AGENTS_BY_ID_QUERY, {'ids': ids}, ['id', 'slug', 'name']
        )
        agents = {graph.parse_agtype(r['id']): r for r in records}
        for request in requests:
            if agent := agents.get(request['request_agent_id']):
                request['agent_slug'] = graph.parse_agtype(agent['slug'])
                request['agent_name'] = graph.parse_agtype(agent['name'])
    return found


#: The longest subject, as the UI cuts a subject from a description.
MAX_SUBJECT_LENGTH = 96

#: The characters of a description that the model reads.
SUBJECT_INPUT_LENGTH = 8000

_LINK = re.compile(r'https?://\S+')


def subject_from(description: str) -> str:
    """Return the first line of ``description`` without its links, cut
    to :data:`MAX_SUBJECT_LENGTH`; the subject when no model answers."""
    return _first_line(_LINK.sub('', description)) or 'Work from a link'


def _first_line(text: str) -> str:
    """Return the first line of ``text``, cut to
    :data:`MAX_SUBJECT_LENGTH`."""
    line = text.strip().split('\n')[0].strip()
    if len(line) <= MAX_SUBJECT_LENGTH:
        return line
    return line[: MAX_SUBJECT_LENGTH - 1].rstrip() + '…'


@tickets_router.post('/subject', response_model=TicketSubjectResponse)
async def suggest_ticket_subject(
    data: TicketSubjectRequest,
    org_id: organizations.MemberOrgId,
    db: graph.Pool,
    anthropic: InjectAnthropicClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:create')),
    ],
) -> dict[str, typing.Any]:
    """Write a subject for a new ticket from its description, with the
    ``imbi-api/ticket-subject`` prompt and its model (the packaged
    prompt and the default model when the CMS has none). When no model
    answers, the subject is the first line of the description and
    ``degraded`` is true.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization.

    """
    description = data.description[:SUBJECT_INPUT_LENGTH]
    fallback = TicketSubject(subject=subject_from(description))
    if not anthropic.available:
        return {'subject': fallback.subject, 'degraded': True}
    result = await prompted.complete(
        db,
        anthropic,
        system_prompts.TICKET_SUBJECT,
        description,
        fallback,
        auth,
        org_id=org_id,
    )
    subject = _first_line(result.data.subject)
    return {
        'subject': subject or fallback.subject,
        'degraded': result.degraded,
    }


@tickets_router.get('/schema', response_model=TicketSchemaResponse)
async def get_ticket_schema(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    type: TicketType = 'task',
    priority: Priority = 'normal',
    label: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    initiative: typing.Annotated[
        InitiativeKey | None,
        fastapi.Query(description='The key of the initiative.'),
    ] = None,
) -> dict[str, typing.Any]:
    """Return the custom fields of a ticket with this type, priority,
    labels, and initiative: one section for each ``Ticket`` blueprint that
    matches, by blueprint priority. A later blueprint overrides an earlier one
    for the same field. ``filterable`` has the custom fields of every
    ``Ticket`` blueprint that the ticket list can filter on.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization.

    """
    matches, filterable = await asyncio.gather(
        custom_fields.matched(
            db, type, priority, normalize_labels(label or []), initiative
        ),
        custom_fields.filterable(db),
    )
    return {
        'sections': custom_fields.sections(matches),
        'filterable': list(filterable.values()),
    }


@tickets_router.get('/labels', response_model=list[TicketLabelCount])
async def list_ticket_labels(
    org_id: OrgId,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    q: str = '',
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=50)] = 10,
) -> list[dict[str, typing.Any]]:
    """List the labels of the org that start with ``q``, most used
    first, each with its number of tickets. ``q`` is normalized as a
    label is, so ``API `` finds ``api``.

    Raises:
        403: The caller is not a member of the org.
        404: No such organization.

    """
    return await store.label_counts(org_id, normalize_label(q), limit)


@tickets_router.get(
    '/feed',
    response_model=_feed.FeedPage[TicketFeedEvent],
    openapi_extra={'x-imbi-ai-tool': False},
)
async def read_ticket_feed(
    org_id: OrgId,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
    after: str | None = None,
    since: str | None = None,
    ticket: str | None = None,
    type: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    limit: _feed.Limit = 100,
) -> dict[str, typing.Any]:
    """Read the ticket events of the organization, oldest first.

    With no ``after`` the page has no events and the current position.
    Give ``cursor`` as ``after`` to read the events that come later.
    ``since`` is the earliest time to read. ``ticket`` is a short id, and
    ``type`` repeats to match any of its values.

    An event is in the feed about 10 seconds after it happens. The turns,
    tool calls, and other reports of a session are not in it. A comment
    of a person is, with the type ``turn``. Delivery is best effort: an
    event that reaches the log late, after the cursor moved past its
    time, is not in the feed.

    Raises:
        400: ``after`` or ``since`` is not valid.
        403: The caller is not a member of the org.
        404: No such ticket.

    """
    ticket_id = (
        str((await _get_task(store, org_id, ticket))['id']) if ticket else ''
    )
    page = await _feed.read(
        tickets.log.FEED_QUERY,
        {
            'organization_id': org_id,
            'ticket_id': ticket_id,
            'types': type or [],
        },
        after=after,
        since=since,
        limit=limit,
    )
    for row in page['data']:
        row['at'] = clickhouse.as_utc(row['at'])
    if not holds(auth, 'initiative:read'):
        page['data'] = hide_initiative_events(page['data'])
    return page


@tickets_router.get('/{short_id}', response_model=AgentTaskDetail)
async def get_agent_task(
    org_id: OrgId, task: ReadableTask, store: tickets.Store
) -> dict[str, typing.Any]:
    """Get a task by its short id (``T-12``).

    The service account of the task's agent can read its own task.
    """
    return {
        **task,
        'agent_activity': await store.agent_activity(task['id']),
        'workflow_run': await store.workflow_run(org_id, task),
    }


@tickets_router.get(
    '/{short_id}/events', response_model=list[AgentTaskEventResponse]
)
async def list_agent_task_events(
    task: ReadableTask,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    after_seq: typing.Annotated[int, fastapi.Query(ge=0)] = 0,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=1000)] = 100,
) -> list[dict[str, typing.Any]]:
    """List the events of a task with ``seq`` after ``after_seq``.

    To read new events, give the ``seq`` of the last event that you
    have as ``after_seq``. The events of an archived task come from
    ClickHouse, in the same shape. The service account of the task's
    agent can read the events of its own task. A caller without
    ``initiative:read`` gets the events of the initiative and its
    stages with an empty payload.
    """
    events = await store.read_log(task, after_seq, limit)
    if holds(auth, 'initiative:read'):
        return events
    return hide_initiative_events(events)


@tickets_router.post('/{short_id}/pause', response_model=AgentTaskResponse)
async def pause_agent_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Set the control value of a task to ``pause``.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed, or a cancel is not done yet.

    """
    return await _set_control(store, org_id, short_id, 'pause', auth)


@tickets_router.post('/{short_id}/resume', response_model=AgentTaskResponse)
async def resume_agent_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Set the control value of a task to ``run``.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed, or a cancel is not done yet.

    """
    return await _set_control(store, org_id, short_id, 'run', auth)


@tickets_router.post('/{short_id}/cancel', response_model=AgentTaskResponse)
async def cancel_agent_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Set the control value of a task, and of each of its open agent
    descendants, to ``cancel``. The descendants run in their own
    sessions, so they go on when only the task gets the cancel. See
    :meth:`tickets.TicketStore.cancel_tree`.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed.

    """
    task = await _set_control(store, org_id, short_id, 'cancel', auth)
    await store.cancel_tree(task, request_actor(auth))
    return task


@tickets_router.delete('/{short_id}', status_code=204)
async def delete_agent_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:delete')),
    ],
) -> None:
    """Delete a closed task, with its events and relations.

    The secret audit and the usage records of the task stay.

    Raises:
        403: The caller has no ``ticket:delete``, or is not a member
            of the org.
        404: No such task.
        409: The task, or a task in its chain, is not closed.

    """
    try:
        task = await store.delete(
            org_id, short_id.upper(), request_actor(auth)
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskOpen as e:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Task {short_id!r} or a task in its chain is not closed,'
                ' or its log is not archived yet'
            ),
        ) from e
    LOGGER.info(
        'Agent task %s (%s) deleted by %s',
        task['short_id'],
        task['id'],
        request_actor(auth).id,
    )


@tickets_router.post(
    '/{short_id}/acknowledge', response_model=AgentTaskResponse
)
async def acknowledge_agent_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: ManagingPerson,
) -> dict[str, typing.Any]:
    """Mark a closed task as needing no more attention.

    The first acknowledgement stays; a repeat returns the task.

    Raises:
        403: The caller is not a person, or not a member of the org.
        404: No such task.
        409: The task is not closed.

    """
    user = auth.require_user
    try:
        return await store.acknowledge(org_id, short_id.upper(), user.email)
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskOpen as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is not closed'
        ) from e


#: The most text of the last agent turn that a retry copies.
RETRY_TURN_LIMIT = 16_000


def _workflow_step_task(
    short_id: str, run_id: str, node_key: str
) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409,
        detail={
            'error': 'workflow_step_task',
            'message': (
                f'Task {short_id} belongs to step {node_key!r} of workflow'
                f' run {run_id}. A retry would not belong to the run, so'
                ' the run would not continue. Use Retry step on the page'
                ' of the run instead: the run continues from this step.'
            ),
            'workflow_run_id': run_id,
            'node_key': node_key,
        },
    )


def retry_description(
    task: dict[str, typing.Any],
    last_turn: str | None,
    note: str | None,
    person: str,
) -> str:
    """Return the description of a retry of ``task``.

    It is the description of the task, then what happened to it: the
    outcome and the last agent turn. Then the note of the person.
    """
    outcome = f'`{task["outcome"]}`'
    if task['outcome_reason']:
        outcome += f': {task["outcome_reason"]}'
    parts = [
        task['description'],
        '---',
        '## Previous attempt',
        f'This task retries {task["short_id"]}, which closed as {outcome}.',
    ]
    if last_turn:
        if len(last_turn) > RETRY_TURN_LIMIT:
            last_turn = last_turn[:RETRY_TURN_LIMIT] + ' …'
        quoted = '\n'.join(f'> {line}' for line in last_turn.splitlines())
        parts += ['The last message from the agent:', quoted]
    if note:
        parts += [f'## Note from {person}', note]
    return '\n\n'.join(parts)


@tickets_router.post(
    '/{short_id}/retry',
    status_code=201,
    response_model=AgentTaskResponse,
    responses={
        200: {
            'model': AgentTaskResponse,
            'description': (
                'A task with this idempotency key exists; it is returned '
                'unchanged.'
            ),
        },
    },
)
async def retry_agent_task(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    data: AgentTaskRetry,
    response: fastapi.Response,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:create')),
    ],
) -> dict[str, typing.Any]:
    """Make a new task that does a closed task again.

    The new task has the agent, title, and projects of the closed task.
    Its description adds what happened to the closed task, and the note
    of the person. The closed task does not change. The caller also
    needs ``ticket:read``, because the new description shows the
    log of the closed task.

    A task that a workflow's agent step made is refused: the copy would
    not belong to the run, so the run would never see its result and
    its later steps would not run (ADR 0021, Agent tasks from
    workflows).

    Raises:
        403: The caller is not a person, not a member of the org, or
            cannot read tasks.
        404: No such task.
        409: The task is not closed, its agent is disabled, or
            ``workflow_step_task``: a workflow step made it.
        422: The agent or a project is no longer in the org, or a
            custom field is not valid now (``custom_fields_invalid``).

    """
    user = auth.require_user
    await _require_read(auth)
    task = await _get_task(store, org_id, short_id)
    if task['assignee_kind'] == 'person':
        raise _person_ticket(short_id)
    if task['status'] != 'closed':
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is not closed'
        )
    step_origin = workflow_step_origin(task)
    if step_origin is not None:
        raise _workflow_step_task(short_id, *step_origin)
    # A repeat returns the first retry before the agent and log reads,
    # which can fail after the first retry succeeded.
    origin = task_origin(auth)
    existing = await _keyed_task(
        store, org_id, origin, data.idempotency_key, response
    )
    if existing is not None:
        return existing
    records = await db.execute(
        _AGENT_SLUG_QUERY,
        {'id': task['agent_id'], 'org_slug': org_slug},
        ['slug'],
    )
    if not records:
        raise _unprocessable('The agent of the task is not in the org')
    last_turn = await store.last_agent_turn(task)
    # A team that is gone is dropped; the retry has no team.
    team = (await _with_teams(db, [task]))[0]['team']
    # Not validated: the projects are stored associations, and a task can
    # have more of them than the 50 that a create request allows. The
    # type and the labels select the blueprints of the custom fields.
    create = AgentTaskCreate.model_construct(
        agent_slug=str(graph.parse_agtype(records[0]['slug'])),
        title=task['title'],
        description=retry_description(task, last_turn, data.note, user.email),
        project_ids=[p['project_id'] for p in task['projects']],
        priority=task['priority'],
        type=task['type'],
        labels=task['labels'] or [],
        team=team['slug'] if team else None,
        custom_fields=await custom_fields.declared_values(
            db,
            task['type'],
            task['priority'],
            task['labels'] or [],
            # The retry has no initiative.
            None,
            task['custom_fields'] or {},
        ),
    )
    return await _create_task(
        db,
        store,
        org_slug,
        org_id,
        create,
        origin,
        data.idempotency_key,
        response,
        auth,
    )


@tickets_router.post('/{short_id}/reassign', response_model=AgentTaskResponse)
async def reassign_agent_task(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    data: AgentTaskReassign,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Give a task a new owner.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed.
        422: The new owner is not a member of the org.

    """
    await organizations.require_members(db, org_slug, {data.owner})
    try:
        return await store.set_owner(
            org_id, short_id.upper(), data.owner, request_actor(auth)
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskClosed as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is closed'
        ) from e


@tickets_router.post('/{short_id}/status', response_model=AgentTaskResponse)
async def set_ticket_status(
    org_id: OrgId,
    short_id: str,
    data: TicketStatusSet,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Move a person ticket to a status, or close it (ADR 0028).

    ``open`` or ``needs_review`` -> ``in_progress``; ``open`` or
    ``in_progress`` -> ``needs_review``; ``open`` or
    ``in_progress`` -> ``blocked`` (with a ``reason``) and back;
    ``closed`` with an ``outcome`` from every status. A ``held`` ticket
    opens when its gating prerequisites are done. The assignee makes
    these changes; other people need ``ticket:manage``. In a process, a
    close as done moves the ticket to its next stage.

    Raises:
        403: The caller is not a person, or is not the assignee and has
            no ``ticket:manage``.
        404: No such task.
        409: The task is closed (``Task ... is closed``), is an agent
            ticket (``agent_ticket``), or cannot move from its status
            (``transition_invalid``). It waits for an approver
            (``gate_open``).

    """
    user = auth.require_user
    task = await _get_task(store, org_id, short_id)
    if (task['assignee'] or '').lower() != user.email.lower():
        await _require_manage(auth)
    try:
        with process_errors():
            return await store.set_person_status(
                org_id,
                task['short_id'],
                data.status,
                request_actor(auth),
                outcome=data.outcome,
                reason=data.reason,
            )
    except tickets.TaskClosed as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is closed'
        ) from e
    except tickets.WrongAssigneeKind as e:
        raise _conflict(
            'agent_ticket',
            f'Task {short_id!r} is an agent ticket; its status follows its '
            'sessions',
        ) from e
    except tickets.TransitionInvalid as e:
        raise _conflict('transition_invalid', str(e)) from e


@tickets_router.post('/{short_id}/hand-off', response_model=AgentTaskResponse)
async def hand_off_ticket(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    data: TicketHandOff,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Hand a ticket to an agent or to a person (ADR 0028).

    The ticket keeps its id, log, owner, parent, dependencies, and cost.
    Its status changes in the same write: ``held`` stays ``held``;
    otherwise a person gets it ``open`` and an agent ``queued``. Open
    requests close as ``withdrawn``. An agent gets the ticket at the
    agent version that it has now, and its task budget caps the budget
    of the ticket (a create refuses a budget above it; a handoff
    lowers it, because the caller did not choose the budget). A person
    ticket to another person changes only the assignee. The owner and
    the assignee make this change; other callers need
    ``ticket:manage``. Any member of the org can take an unassigned
    person ticket for themselves. To an agent, the caller also needs
    ``ticket:create``, and the owner must be able to make tickets (see
    :func:`may_create`), as for a create: the agent works for the
    owner. An agent hands off its own ticket, to a person only, with
    the harness tool ``hand_off``.

    Raises:
        403: The caller is not the owner or the assignee and has no
            ``ticket:manage``; or, to take an unassigned ticket, the
            caller has no ``ticket:read``; or, to an agent, the caller
            has no ``ticket:create`` or the owner cannot make tickets
            (``owner_forbidden``).
        404: No such task.
        409: The task is closed, is an agent ticket and goes to an agent
            (``agent_ticket``), has an open session (``session_open``),
            has a pinned chain (``chain_pinned``), or a cancel is not
            done yet. It waits for an approver, and the request names
            somebody else (``gate_open``). The agent is disabled.
            Another person took the unassigned ticket first, or
            ``only_unassigned`` is true and the ticket has an assignee
            (``ticket_changed``).
        422: The agent or the person is not in the org.

    """
    task = await _get_task(store, org_id, short_id)
    check: abc.Callable[[dict[str, typing.Any]], bool] | None = None
    if _picks_up(auth, task, data):
        await _require_read(auth)
        # A second Take must not overwrite the first: the locked row
        # must still have no assignee.
        check = unassigned
    else:
        await _require_party_or_manage(auth, task)
        if data.only_unassigned:
            check = unassigned
    if data.assignee_kind == 'agent' == task['assignee_kind']:
        raise agent_ticket(short_id)
    if data.return_step and not owners.is_person(task['owner']):
        raise _unprocessable(
            'return_step needs an owner who is a person; the service '
            f'account of an agent owns {short_id!r}'
        )
    if data.assignee_kind == 'person':
        to = await person_assignee(db, org_slug, data.assignee)
    else:
        to = await _agent_for_owner(
            db, org_slug, task['owner'], auth, data.agent_slug or ''
        )
    try:
        with write_errors(short_id):
            return await store.hand_off(
                org_id,
                task['short_id'],
                dataclasses.replace(
                    to, note=data.note, return_step=data.return_step
                ),
                request_actor(auth),
                check=check,
            )
    except tickets.TaskChanged as e:
        raise _conflict(
            'ticket_changed', f'Task {short_id} was taken; read it again'
        ) from e
    except tickets.WrongAssigneeKind as e:
        raise agent_ticket(short_id) from e
    except tickets.SessionOpen as e:
        raise _session_open(short_id) from e
    except tickets.ChainPinned as e:
        raise _conflict(
            'chain_pinned',
            f'A runner holds the chain of task {short_id!r}; hand it off '
            'when the runner lets it go',
        ) from e


def _ticket_changed(short_id: str) -> fastapi.HTTPException:
    return _conflict(
        'ticket_changed',
        f'The owner or the assignee of task {short_id!r} changed; '
        'read it again',
    )


def _chain_pinned(short_id: str) -> fastapi.HTTPException:
    return _conflict(
        'chain_pinned',
        f'A runner works task {short_id!r} now; try again later',
    )


def _session_open(short_id: str) -> fastapi.HTTPException:
    return _conflict(
        'session_open',
        f'Task {short_id!r} has an open session; pause it and hand it '
        'off when the session closes',
    )


def _picks_up(
    auth: permissions.AuthContext,
    task: dict[str, typing.Any],
    data: TicketHandOff,
) -> bool:
    """Whether the caller takes an unassigned person ticket for
    themselves: any member of the org can."""
    return (
        auth.user is not None
        and task['assignee_kind'] == 'person'
        and task['assignee'] is None
        and data.assignee_kind == 'person'
        and (data.assignee or '').lower() == auth.user.email.lower()
    )


#: The fields of :class:`TicketUpdate` that the owner and the assignee
#: change without ``ticket:manage``.
_TEXT_FIELDS = frozenset({'title', 'description'})


def holds(auth: permissions.AuthContext, needed: str) -> bool:
    """Whether the caller has the permission."""
    return auth.is_admin or common_permissions.holds(needed, auth.permissions)


def _manages(auth: permissions.AuthContext) -> bool:
    """Whether the caller has ``ticket:manage``."""
    return holds(auth, 'ticket:manage')


def _is_party(
    auth: permissions.AuthContext, task: dict[str, typing.Any]
) -> bool:
    """Whether the caller is the owner or the assignee of the ticket."""
    people = {task['owner'].lower(), (task['assignee'] or '').lower()}
    return auth.user is not None and auth.user.email.lower() in people


def unassigned(row: dict[str, typing.Any]) -> bool:
    """Whether the locked row is a person ticket with no assignee."""
    return row['assignee_kind'] == 'person' and row['assignee'] is None


async def _require_party_or_manage(
    auth: permissions.AuthContext, task: dict[str, typing.Any]
) -> None:
    """Pass the owner and the assignee of the ticket; other callers,
    also a caller that is not a person, need ``ticket:manage``."""
    if not _is_party(auth, task):
        await _require_manage(auth)


async def _agent_for_owner(
    db: graph.Graph,
    org_slug: str,
    owner: str,
    auth: permissions.AuthContext,
    slug: str,
    *,
    by_id: bool = False,
) -> tickets.HandOff:
    """Return the agent ``slug`` as the assignee of a ticket of
    ``owner``. As for a create, the caller needs ``ticket:create``, and
    the owner must be able to make tickets: the agent works for the
    owner.

    Raises:
        403: The caller has no ``ticket:create``, or the owner cannot
            make tickets (``owner_forbidden``).
        409: The agent is disabled.
        422: The agent is not in the org.

    """
    await _require_create(auth)
    if not await may_create(db, org_slug, owner):
        raise autonomous.forbidden(
            'owner_forbidden',
            f'{owner!r} cannot make agent tickets in organization '
            f'{org_slug!r}.',
        )
    return await agent_assignee(db, org_slug, slug, by_id=by_id)


@tickets_router.post('/{short_id}/reopen', response_model=AgentTaskResponse)
async def reopen_ticket(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    data: TicketReopen,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Reopen a closed ticket (ADR 0028).

    The outcome and ``closed_at`` clear, and the ``reopened`` event
    records the old outcome and the reason. A person ticket returns to
    ``open``, an agent ticket to ``queued`` with a new chain, so a new
    session starts. The ticket keeps its assignee, or gets the new
    assignee of the request. The owner and the assignee can reopen a
    ticket; other people need ``ticket:manage``. A reopen to an agent,
    kept or new, is checked as a handoff to an agent: the caller needs
    ``ticket:create``, the owner must be able to make tickets, and the
    agent must be enabled. The ticket gets the agent version that the
    agent has now, and the task budget of the agent caps its budget.

    Raises:
        403: The caller is not a person, or has no permission; or the
            owner cannot make tickets (``owner_forbidden``).
        404: No such task.
        409: The task is not closed (``not_closed``), a runner holds its
            chain (``chain_pinned``), the workflow runs of its last
            close have not all started (``triggers_pending``), a swarm
            run made it (``swarm_ticket``), or the agent is disabled.
        422: The assignee is not in the org.

    """
    _ = auth.require_user  # Only a person reopens a ticket.
    task = await _get_task(store, org_id, short_id)
    await _require_party_or_manage(auth, task)
    owner = task['owner']
    if data.assignee_kind == 'person':
        to = await person_assignee(db, org_slug, data.assignee)
    elif data.assignee_kind == 'agent':
        slug = data.agent_slug or ''
        to = await _agent_for_owner(db, org_slug, owner, auth, slug)
    elif task['assignee_kind'] == 'agent':
        # The agent of the ticket, at what it has now.
        to = await _agent_for_owner(
            db, org_slug, owner, auth, task['agent_id'], by_id=True
        )
    else:
        to = tickets.HandOff('person', assignee=task['assignee'])
    try:
        return await store.reopen(
            org_id, task['short_id'], data.reason, request_actor(auth), to
        )
    except tickets.TaskOpen as e:
        raise _conflict(
            'not_closed', f'Task {short_id!r} is not closed'
        ) from e
    except tickets.ReopenRefused as e:
        raise _conflict(e.reason, str(e)) from e


@tickets_router.post('/{short_id}/stage', response_model=AgentTaskResponse)
async def move_ticket_stage(
    org_id: OrgId,
    short_id: str,
    data: TicketStageSet,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Move a ticket to another stage of its process (ADR 0039).

    The holder of the stage gets the ticket with the note. A ticket can go
    back to each earlier stage, and then passes the gates after it again.
    It can go forward when no gate is in the way. The owner and the
    assignee make this change; other people need ``ticket:manage``.

    Raises:
        403: The caller is not a person, or has no permission.
        404: No such task.
        409: The task is closed, or its initiative has no process
            (``stage_changed``). ``gate_open``: an approver must decide
            first. ``session_open``: an agent works the ticket.
        422: ``stage_unknown``.

    """
    _ = auth.require_user
    task = await _get_task(store, org_id, short_id)
    await _require_party_or_manage(auth, task)
    check = None if _manages(auth) else functools.partial(_is_party, auth)
    with stage_errors(short_id):
        return await store.move_stage(
            org_id,
            task['short_id'],
            data.stage,
            data.note,
            request_actor(auth),
            check=check,
        )


@tickets_router.post('/{short_id}/decision', response_model=AgentTaskResponse)
async def decide_ticket_stage(
    org_id: OrgId,
    short_id: str,
    data: TicketDecision,
    store: tickets.Store,
    auth: TaskReader,
) -> dict[str, typing.Any]:
    """Answer for a ticket that waits for an approver (ADR 0039).

    Only the person who holds the role that approves the stage can answer.
    The roles of the initiative say who that is; a role of the ticket does
    not count. A yes moves the ticket on. A no moves it to the stage that
    the process names, or closes it.

    Raises:
        403: The caller does not hold the role (``not_approver``).
        404: No such task.
        409: The task is closed, or does not wait at this stage
            (``stage_changed``). ``session_open``: an agent works it.

    """
    _ = auth.require_user
    with stage_errors(short_id):
        return await store.decide_stage(
            org_id,
            short_id.upper(),
            data.stage,
            data.decision,
            data.note,
            request_actor(auth),
        )


@tickets_router.post('/{short_id}/override', response_model=AgentTaskResponse)
async def override_ticket_stage(
    org_id: OrgId,
    short_id: str,
    data: TicketOverride,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('initiative:override')),
    ],
) -> dict[str, typing.Any]:
    """Move a ticket past its approver, as an administrator (ADR 0039).

    The log of the ticket records this as an override with its reason, not
    as a decision of the role.

    Raises:
        403: The caller is not a person with ``initiative:override``.
        404: No such task.
        409: The task is closed, or does not wait at this stage
            (``stage_changed``). ``session_open``: an agent works it.

    """
    _ = auth.require_user
    with stage_errors(short_id):
        return await store.decide_stage(
            org_id,
            short_id.upper(),
            data.stage,
            'yes',
            data.reason,
            request_actor(auth),
            override=True,
        )


@contextlib.contextmanager
def stage_errors(short_id: str) -> abc.Generator[None]:
    """Map the errors of a move or a decision to HTTP errors."""
    try:
        with write_errors(short_id):
            yield
    except tickets.StageChanged as e:
        raise _conflict(
            'stage_changed',
            f'Task {short_id!r} does not wait at this stage; read it again',
        ) from e
    except tickets.NotApprover as e:
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'not_approver',
                'message': 'You do not hold the role that approves this stage',
            },
        ) from e
    except tickets.TicketHeld as e:
        raise _conflict(
            'task_held',
            f'A prerequisite holds task {short_id!r}; close it first',
        ) from e
    except tickets.TaskChanged as e:
        raise _ticket_changed(short_id) from e
    except tickets.SessionOpen as e:
        raise _session_open(short_id) from e
    except tickets.ChainPinned as e:
        raise _chain_pinned(short_id) from e


def _skips_gates(auth: permissions.AuthContext) -> bool:
    """Whether the caller can take a ticket out of a process before its
    gates: a person who can change the process."""
    return auth.user is not None and holds(auth, 'initiative:process')


def agent_ticket(short_id: str) -> fastapi.HTTPException:
    """409 for a handoff of an agent ticket to an agent."""
    return _conflict(
        'agent_ticket',
        f'Task {short_id!r} is an agent ticket; hand it off to a person',
    )


@tickets_router.post('/{short_id}/priority', response_model=AgentTaskResponse)
async def set_agent_task_priority(
    org_id: OrgId,
    short_id: str,
    data: AgentTaskPriority,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Set the priority of a task.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed.

    """
    try:
        return await store.set_priority(
            org_id, short_id.upper(), data.priority, request_actor(auth)
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskClosed as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is closed'
        ) from e


@tickets_router.patch('/{short_id}', response_model=AgentTaskResponse)
async def update_ticket(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    data: TicketUpdate,
    db: graph.Pool,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Change the title, the description, the type, the due date, the
    labels, the roles, or the team of a ticket. Only the fields in the
    body change; each one that changes writes ``<field>.changed``.
    Labels and role names are normalized.

    The owner and the assignee change the title and the description;
    other callers, and every other field, need ``ticket:manage``. The
    text of an agent ticket changes only before the agent claims it
    (``held`` or ``queued``): the agent works from the text it read.

    Raises:
        403: The caller has no ``ticket:manage`` for the change.
        404: No such task.
        409: The task is closed, its roles changed while this
            request checked them (``roles_changed``), the caller is no
            longer its owner or assignee (``ticket_changed``), or the
            agent claimed it (``ticket_claimed``). For a new ``stage`` on
            a ticket that follows a process: ``gate_open``,
            ``stage_refused``, or ``session_open``.
        422: A person in ``roles`` is not in the org, ``team`` is not
            a team of the org (``team_not_found``), or a custom field
            is not valid (``custom_fields_invalid``; only the sent
            fields are checked, against the blueprints that match the
            ticket after the change).

    """
    text = data.model_fields_set & _TEXT_FIELDS
    if not text or data.model_fields_set - _TEXT_FIELDS:
        await _require_manage(auth)
    changes = data.model_dump(include=data.model_fields_set)
    if 'team' in changes:
        del changes['team']
        changes['team_id'] = await team_id(db, org_id, data.team)
    known: dict[str, str] | None = None
    roles_read: dict[str, str] | None = None
    task = (
        await _get_task(store, org_id, short_id)
        if data.roles or data.custom_fields or text
        else None
    )
    check: abc.Callable[[dict[str, typing.Any]], bool] | None = None
    if task is not None and text:
        await _require_party_or_manage(auth, task)
        if not _manages(auth):
            # The caller must still be a party under the row lock.
            check = functools.partial(_is_party, auth)
    if task is not None and data.custom_fields:
        matches = await custom_fields.matched(
            db,
            changes.get('type', task['type']),
            task['priority'],
            changes.get('labels', task['labels']),
            custom_fields.initiative_key(task),
        )
        changes['custom_fields'] = custom_fields.validate(
            matches,
            data.custom_fields,
            partial=True,
            process=tickets.in_process(task),
        )
    if task is not None and data.roles:
        known = task['roles'] or {}
        roles_read = tickets.effective_roles(task)
        await role_members(db, org_slug, data.roles, known)
    with write_errors(short_id):
        try:
            # The roles that were not checked must still be there.
            return await store.set_fields(
                org_id,
                short_id.upper(),
                changes,
                request_actor(auth),
                roles_read=roles_read,
                check=check,
                unclaimed=bool(text),
            )
        except tickets.RolesChanged as e:
            raise _conflict(
                'roles_changed',
                f'The roles of task {short_id!r} changed; try again',
            ) from e
        except tickets.TaskChanged as e:
            raise _ticket_changed(short_id) from e
        except tickets.TaskClaimed as e:
            raise _conflict(
                'ticket_claimed',
                f'The agent claimed task {short_id!r}; reply on it to '
                'change what it does',
            ) from e
        except tickets.SessionOpen as e:
            raise _session_open(short_id) from e
        except tickets.ChainPinned as e:
            raise _chain_pinned(short_id) from e


@tickets_router.post('/{short_id}/rank', response_model=AgentTaskResponse)
async def rank_ticket(
    org_id: OrgId,
    short_id: str,
    data: TicketRank,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Move a ticket in the backlog: right after the backlog ticket
    ``after``, or first. The backlog is the tickets that have not
    started (``held``, ``queued``, ``open``), in the order of work. The
    rank decides the order in an initiative; the initiatives in a pool
    take turns. Unranked tickets down to ``after`` get ranks too, so the
    order that a person saw stays.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed, or ``placed_by_person``: the caller is
            an agent and a person placed the ticket.
        422: ``after`` is not a backlog ticket of the org.

    """
    after = data.after.upper() if data.after else None
    with write_errors(short_id):
        try:
            return await store.rank(
                org_id, short_id.upper(), after, request_actor(auth)
            )
        except tickets.TaskNotFound as e:
            if after is None or str(e) != after:
                raise
            raise _unprocessable(f'{after!r} is not in the backlog') from e


@tickets_router.put(
    '/{short_id}/progress-note', response_model=AgentTaskResponse
)
async def set_progress_note(
    org_id: OrgId,
    short_id: str,
    data: TicketProgressNote,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Set or clear the progress note of an open person ticket, with
    ``progress_note.changed``. The owner and the assignee set it; other
    callers need ``ticket:manage``. A handoff or a close clears it.

    Raises:
        403: The caller is not the owner or the assignee and has no
            ``ticket:manage``.
        404: No such task.
        409: The task is closed, or is an agent ticket
            (``agent_ticket``).

    """
    task = await _get_task(store, org_id, short_id)
    await _require_party_or_manage(auth, task)
    try:
        with write_errors(short_id):
            return await store.set_progress_note(
                org_id, task['short_id'], data.note, request_actor(auth)
            )
    except tickets.WrongAssigneeKind as e:
        raise agent_ticket(short_id) from e


@tickets_router.post('/{short_id}/nudge', status_code=204)
async def nudge_ticket(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> fastapi.Response:
    """Remind the person assignee of an open ticket in Slack: a direct
    message in the thread of the ticket, as a handoff is. The ticket
    log gets ``nudged``. One nudge of a ticket is allowed every four
    hours.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed (``ticket_closed``), is not assigned to
            a person (``not_a_person_ticket``), or is assigned to the
            caller (``own_ticket``).
        429: The ticket was nudged in the last four hours. The
            ``Retry-After`` header gives the seconds to wait.
        503: Imbi cannot send messages now.

    """
    task = await _get_task(store, org_id, short_id)
    if task['status'] == 'closed':
        raise _conflict('ticket_closed', f'Task {short_id!r} is closed')
    if task['assignee_kind'] != 'person' or not task['assignee']:
        raise _conflict(
            'not_a_person_ticket',
            f'Task {short_id!r} is not assigned to a person',
        )
    if auth.user is not None and (
        task['assignee'].lower() == auth.user.email.lower()
    ):
        raise _conflict('own_ticket', f'Task {short_id!r} is yours')
    ticket_id = str(task['id'])
    try:
        wait = await handoffs.claim_nudge(ticket_id)
    except RuntimeError as e:
        raise fastapi.HTTPException(
            status_code=503, detail='Messages are not available'
        ) from e
    if wait:
        raise fastapi.HTTPException(
            status_code=429,
            detail=f'Task {short_id!r} was nudged recently',
            headers={'Retry-After': str(wait)},
        )
    try:
        with write_errors(short_id):
            task, event = await store.nudge(
                org_id, short_id.upper(), request_actor(auth)
            )
        await handoffs.nudge(task, event)
    except Exception:
        # A failed release must not hide the original error.
        try:
            await handoffs.release_nudge(ticket_id)
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Failed to release the nudge claim of %s',
                short_id,
                exc_info=True,
            )
        raise
    return fastapi.Response(status_code=204)


@tickets_router.delete('/{short_id}/rank', response_model=AgentTaskResponse)
async def unrank_ticket(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Take the backlog rank of a ticket away, so it is unranked again
    (the undo of a first rank). The other tickets keep their ranks.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: The task is closed, or ``placed_by_person``: the caller is
            an agent and a person placed the ticket.

    """
    with write_errors(short_id):
        return await store.unrank(
            org_id, short_id.upper(), request_actor(auth)
        )


@tickets_router.post(
    '/{short_id}/requests/{request_id}/resolve',
    status_code=201,
    response_model=AgentTaskRequestResolveResponse,
    responses={
        200: {
            'model': AgentTaskRequestResolveResponse,
            'description': (
                'The caller already resolved the request this way; it is '
                'returned unchanged.'
            ),
        },
    },
)
async def resolve_agent_task_request(
    org_id: OrgId,
    short_id: str,
    request_id: uuid.UUID,
    data: AgentTaskRequestResolve,
    response: fastapi.Response,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:resolve')),
    ],
) -> dict[str, typing.Any]:
    """Answer a feedback request, or approve or reject an approval.

    Only a person can resolve a request, so an agent can never resolve
    its own request or one of its subagent (I6). An approval names the
    digests that the person reviewed; they must be the digests of the
    request (I3). The resolution records the person, the time, the
    channel, the constraints, and the approved digests (I9).

    The status is 201 when this call resolves the request. When the
    same person sends the same resolution again, the status is 200 and
    nothing changes. A request that someone else resolved is a
    ``409 request_resolved`` that names who resolved it (I4).

    Raises:
        403: The caller is not a person, has no ``ticket:resolve``,
            or is not a member of the org.
        404: No such task or request.
        409: ``task_closed``, ``request_resolved``, ``request_expired``,
            or ``digest_mismatch``.
        413: The resolution is larger than :data:`MAX_PAYLOAD_BYTES`.
        422: The status does not fit the kind of the request.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    check_payload_size('The resolution', data.model_dump(mode='json'))
    try:
        task, request, created = await store.resolve_request(
            org_id,
            short_id.upper(),
            request_id,
            tickets.Resolution(
                status=data.status,
                answer=data.answer,
                constraints=data.constraints,
                artifact_digests=data.artifact_digests,
            ),
            request_actor(auth),
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.RequestNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Request {request_id} not found'
        ) from e
    except tickets.TaskClosed as e:
        raise _conflict('task_closed', f'Task {short_id!r} is closed') from e
    except tickets.RequestNotOpen as e:
        if e.request['status'] == 'open':
            raise _conflict(
                'request_expired', f'Request {request_id} expired'
            ) from e
        raise _conflict(
            'request_resolved',
            f'Request {request_id} is {e.request["status"]} by '
            f'{e.request["resolved_by"]}',
            status=e.request['status'],
            resolved_by=e.request['resolved_by'],
            resolved_at=e.request['resolved_at'].isoformat(),
        ) from e
    except tickets.DigestMismatch as e:
        raise _conflict(
            'digest_mismatch',
            'The artifacts changed; the approval is void. Review the '
            'request again.',
        ) from e
    except tickets.ResolutionInvalid as e:
        raise _unprocessable(str(e)) from e
    if not created:
        response.status_code = 200
    return {'request': request, 'task': task}


@tickets_router.post('/{short_id}/reply', response_model=AgentTaskResponse)
async def reply_agent_task(
    org_id: OrgId,
    short_id: str,
    data: AgentTaskReply,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Write a reply from a person to the agent (H3).

    The reply is a ``turn`` event with the person and the channel. The
    harness reads it by seq at its next turn boundary (H7). With
    ``hold``, the control value also changes to ``pause``, in the same
    transaction (Reply and hold).

    A closed ticket takes the reply as a comment and stays closed: the
    reply does not reopen it or start its agent.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``hold`` and the task is closed, ``hold`` and a cancel is
            not done yet, or ``slack_channel_id`` is not the code channel
            of the ticket (``slack_channel_not_connected``), also on a
            closed ticket.
        413: The reply is larger than :data:`MAX_PAYLOAD_BYTES`.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    check_payload_size('The reply', data.model_dump(mode='json'))
    try:
        return await store.reply(
            org_id,
            short_id.upper(),
            data.body,
            request_actor(auth),
            hold=data.hold,
            slack_channel_id=data.slack_channel_id,
            on_closed=True,
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e
    except tickets.TaskClosed as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Task {short_id!r} is closed'
        ) from e
    except tickets.CancelPending as e:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Task {short_id!r} has a cancel that is not done yet',
        ) from e
    except tickets.WrongAssigneeKind as e:
        raise _person_ticket(short_id) from e
    except tickets.SlackChannelNotConnected as e:
        raise _conflict(
            'slack_channel_not_connected',
            f'This Slack channel is not the code channel of {short_id}',
        ) from e


@tickets_router.post(
    '/{short_id}/checks',
    status_code=201,
    response_model=AgentTaskEventResponse,
)
async def report_ticket_check(
    org_id: OrgId,
    short_id: str,
    data: TicketCheckReport,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:check')),
    ],
) -> dict[str, typing.Any]:
    """Report a check on the work of a ticket (D9), such as the health of
    a deploy. Imbi writes a ``check.reported`` event with the caller as
    the actor. A failed check holds the promotions of the ticket, and a
    check that fails after Imbi promoted the work sends the ticket back
    (ADR 0039). A ``pending`` check holds the promotions until its result
    comes. With no result after ``timeout_minutes``, Imbi reports it as
    failed. That holds the promotions, but it does not send the ticket
    back. The ticket can be closed: a deploy that closed it can
    still fail its checks. Imbi watches a ticket that its deploy closed
    for 24 hours. After that time, or on a ticket that Imbi did not
    close, Imbi records the check, but the check does not send the ticket
    back.

    Raises:
        403: The caller has no ``ticket:check``.
        404: No such task.

    """
    try:
        return await store.report_check(
            org_id,
            short_id.upper(),
            data.model_dump(mode='json', exclude_none=True),
            request_actor(auth),
        )
    except tickets.TaskNotFound as e:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        ) from e


@tickets_router.put(
    '/{short_id}/slack-channel', response_model=AgentTaskResponse
)
async def set_ticket_slack_channel(
    org_id: OrgId,
    short_id: str,
    data: TicketSlackChannel,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Connect the Slack code channel of a ticket. The slackbot calls it,
    as the person who asked for the channel, after it made the channel.
    The same channel again changes nothing.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``, or
            is not a member of the org.
        404: No such task.
        409: The task is closed, or it has a different code channel.
        503: The channel is set, but its Valkey key was not written; a
            repeat writes it.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    try:
        with write_errors(short_id):
            task = await store.set_slack_channel(
                org_id, short_id.upper(), data.channel_id, request_actor(auth)
            )
    except tickets.SlackChannelSet as e:
        raise _slack_channel_set(short_id) from e
    try:
        await code_channel.connect(task)
    except Exception as e:
        LOGGER.exception('Could not keep the code channel of %s', short_id)
        raise fastapi.HTTPException(
            status_code=503,
            detail='The channel is set, but replies cannot reach it yet. '
            'Try again.',
        ) from e
    return task


@tickets_router.delete(
    '/{short_id}/slack-channel', response_model=AgentTaskResponse
)
async def clear_ticket_slack_channel(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Disconnect the Slack code channel of a ticket, for example a
    channel that is not a Slack code channel. Then a new one can be
    connected. The Slack channel stays.

    Raises:
        403: The caller has no ``ticket:manage``.
        404: No such task.
        409: The task is closed.

    """
    with write_errors(short_id):
        return await store.clear_slack_channel(
            org_id, short_id.upper(), request_actor(auth)
        )


def _slack_channel_set(short_id: str) -> fastapi.HTTPException:
    return _conflict(
        'slack_channel_set', f'Task {short_id!r} has a Slack code channel'
    )


@tickets_router.post('/{short_id}/slack-channel/start', status_code=202)
async def start_ticket_slack_channel(
    org_slug: str,
    task: ReadableTask,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> None:
    """Ask the slackbot to make the Slack code channel of a ticket and
    to invite the caller. The slackbot connects the channel with
    ``PUT /slack-channel`` when it is made.

    Raises:
        403: The caller is not a person, or has no ``ticket:manage``.
        404: No such task.
        409: The task is closed, or it has a code channel.
        503: The request could not be sent to the slackbot.

    """
    user = auth.require_user  # raises 403 for a caller that is not a person
    short_id = task['short_id']
    if task['status'] == 'closed':
        raise _conflict('task_closed', f'Task {short_id!r} is closed')
    if task['slack_channel_id']:
        raise _slack_channel_set(short_id)
    if not await code_channel.start(org_slug, short_id, user.email):
        raise fastapi.HTTPException(
            status_code=503, detail='The Slack bot cannot be reached'
        )


@tickets_router.get('/{short_id}/place', response_model=TicketPlace)
async def get_ticket_place(
    task: ReadableTask,
    store: tickets.Store,
    _auth: TaskReader,
    _initiatives: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('initiative:read')),
    ],
) -> dict[str, typing.Any]:
    """Explain the place of a ticket in the order of work: its place in
    the pool and in its initiative, the due and the actual share of the
    initiative, what the ticket waits on, and who placed it. The caller
    also needs ``initiative:read``: the answer is about the initiative.

    Raises:
        403: The caller has no ``initiative:read``.
        404: No such ticket.
        409: ``not_in_backlog``: the ticket started or is closed.

    """
    found = await store.place(task)
    if found is None:
        raise _conflict(
            'not_in_backlog',
            f'Ticket {task["short_id"]} is not in the backlog',
        )
    place, waits_on = found
    return {
        **place._asdict(),
        'pool': 'agents' if place.pool == order.AGENTS else 'team',
        'waits_on': waits_on,
        'backlog_rank': task['backlog_rank'],
        'rank_placed_by': task['rank_placed_by'],
    }


@tickets_router.get('/{short_id}/relations', response_model=AgentTaskRelations)
async def get_agent_task_relations(
    task: ReadableTask, store: tickets.Store, _auth: TaskReader
) -> dict[str, typing.Any]:
    """List the tasks related to a task: the tasks it requires, the
    tasks that require it, and its parent and children (delegation).

    The caller needs ``ticket:read``, also the service account of the
    task's agent: the relations show other tasks.
    """
    return await store.relations(task)


@tickets_router.get('/{short_id}/links', response_model=list[ListedTicketLink])
async def list_ticket_links(
    org_slug: str,
    task: ReadableTask,
    store: tickets.Store,
    db: graph.Pool,
    _auth: TaskReader,
) -> list[dict[str, typing.Any]]:
    """List the links of a ticket, oldest first: pull requests, each with
    its state, and reference URLs."""
    links = await store.links(task['organization_id'], task['id'])
    urls = [link['url'] for link in links if link['kind'] == 'pull_request']
    try:
        states = await initiative_facts.pull_request_states(db, org_slug, urls)
    except Exception:
        # The links are of use without the states.
        LOGGER.exception(
            'Could not read the pull request states of %s', task['short_id']
        )
        return links
    return [
        {**link, 'state': states.get(tickets.url_key(link['url']))}
        if link['kind'] == 'pull_request'
        else link
        for link in links
    ]


#: The response of an add-link route when the ticket has the URL.
LINK_EXISTS_RESPONSE: dict[int | str, dict[str, typing.Any]] = {
    200: {'model': TicketLink, 'description': 'The ticket has the URL'}
}


@tickets_router.post(
    '/{short_id}/links',
    response_model=TicketLink,
    status_code=201,
    responses=LINK_EXISTS_RESPONSE,
)
async def add_ticket_link(
    org_id: OrgId,
    short_id: str,
    data: TicketLinkSet,
    response: fastapi.Response,
    store: tickets.Store,
    auth: ManagingPerson,
) -> dict[str, typing.Any]:
    """Add a link to a ticket; it gets a ``link.added`` event. When the
    ticket has the URL, nothing changes and the status is 200.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    link = tickets.Link(data.url, data.title, data.kind)
    with relation_errors():
        row, created = await store.add_link(
            org_id, short_id.upper(), link, request_actor(auth)
        )
    if not created:
        response.status_code = 200
    return row


@tickets_router.delete('/{short_id}/links', status_code=204)
async def remove_ticket_link(
    org_id: OrgId,
    short_id: str,
    url: typing.Annotated[str, fastapi.Query(max_length=2048)],
    store: tickets.Store,
    auth: ManagingPerson,
) -> None:
    """Remove a link, by its URL; the ticket gets a ``link.removed``
    event. When the ticket has no such link, nothing changes.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    with relation_errors():
        await store.remove_link(
            org_id, short_id.upper(), url, request_actor(auth)
        )


@tickets_router.get(
    '/{short_id}/attachments', response_model=list[TicketAttachment]
)
async def list_ticket_attachments(
    task: ReadableTask, db: graph.Pool, _auth: TaskReader
) -> list[dict[str, typing.Any]]:
    """List the files that are attached to a ticket, oldest first."""
    found = await db.match(
        api_models.Upload,
        {'org_id': task['organization_id'], 'ticket_id': str(task['id'])},
        order_by='created_at',
    )
    return [upload.model_dump() for upload in found]


async def _attachable_task(
    org_id: OrgId,
    short_id: str,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Return the task when the caller can change its attachments.

    Raises:
        403: The caller is not the owner or the assignee, and has no
            ``ticket:manage``.
        404: No such task.
        409: ``task_archived``.

    """
    task = await _get_task(store, org_id, short_id)
    await _require_party_or_manage(auth, task)
    if task['log_archived_at'] is not None:
        with relation_errors():
            raise tickets.TaskArchived(task['short_id'])
    return task


#: The task in the path, when the caller can change its attachments.
AttachableTask = typing.Annotated[
    dict[str, typing.Any], fastapi.Depends(_attachable_task)
]


def _attachment_payload(upload: api_models.Upload) -> dict[str, typing.Any]:
    return upload.model_dump(
        include={'id', 'filename', 'content_type', 'size'}
    )


@tickets_router.post(
    '/{short_id}/attachments',
    response_model=TicketAttachment,
    status_code=201,
)
async def add_ticket_attachment(
    task: AttachableTask,
    file: fastapi.UploadFile,
    store: tickets.Store,
    db: graph.Pool,
    storage_client: storage.InjectStorageClient,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> dict[str, typing.Any]:
    """Attach a file to a ticket; it gets an ``attachment.added`` event.

    The file can be of any type, up to ``S3_MAX_FILE_SIZE`` bytes.

    Raises:
        400: The file is too large.
        403: The caller is not the owner or the assignee and has no
            ``ticket:manage``, or is not a member of the org.
        404: No such task.
        409: ``task_archived``.

    """
    upload = await uploads.store_attachment(
        file,
        storage_client,
        db,
        task['organization_id'],
        str(task['id']),
        task['short_id'],
        auth.principal_name,
    )
    try:
        with relation_errors():
            await store.attachment_event(
                task['organization_id'],
                task['short_id'],
                'attachment.added',
                _attachment_payload(upload),
                request_actor(auth),
            )
    except Exception:
        # The ticket was archived or deleted during the upload.
        await upload_orgs.delete_uploads(db, storage_client, [upload])
        raise
    return upload.model_dump()


@tickets_router.delete(
    '/{short_id}/attachments/{attachment_id}', status_code=204
)
async def remove_ticket_attachment(
    task: AttachableTask,
    attachment_id: str,
    store: tickets.Store,
    db: graph.Pool,
    storage_client: storage.InjectStorageClient,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> None:
    """Delete an attached file; the ticket gets an ``attachment.removed``
    event.

    Raises:
        403: The caller is not the owner or the assignee and has no
            ``ticket:manage``, or is not a member of the org.
        404: No such task or attachment.
        409: ``task_archived``.

    """
    upload = await uploads.find_upload(
        db, task['organization_id'], attachment_id, str(task['id'])
    )
    # The event is first: it fails if the ticket was archived after the
    # check, and the file then stays. A failed delete can be tried again.
    with relation_errors():
        await store.attachment_event(
            task['organization_id'],
            task['short_id'],
            'attachment.removed',
            _attachment_payload(upload),
            request_actor(auth),
        )
    await upload_orgs.delete_uploads(db, storage_client, [upload])


#: Serves the attached files. It is not in ``org_router``, because a
#: browser link sends the access cookie and no ``Authorization`` header.
ticket_files_router = fastapi.APIRouter(tags=['Agent Tasks'])


@ticket_files_router.get('/{short_id}/attachments/{attachment_id}')
async def get_ticket_attachment(
    org_id: uploads.CookieMemberOrgId,
    short_id: str,
    attachment_id: str,
    store: tickets.Store,
    db: graph.Pool,
    storage_client: storage.InjectStorageClient,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('ticket:read', allow_cookie=True)
        ),
    ],
) -> fastapi.responses.Response:
    """Serve an attached file. An image or a PDF opens in the browser;
    every other type downloads.

    Raises:
        403: The caller has no ``ticket:read``, or is not a member of
            the org.
        404: No such task or attachment.

    """
    task = await _get_task(store, org_id, short_id)
    upload = await uploads.find_upload(
        db, org_id, attachment_id, str(task['id'])
    )
    return await uploads.serve_attachment(storage_client, upload)


@tickets_router.put('/{short_id}/requires/{prerequisite}', status_code=204)
async def add_agent_task_dependency(
    org_id: OrgId,
    short_id: str,
    prerequisite: str,
    store: tickets.Store,
    auth: ManagingPerson,
    data: TicketDependencySet = TicketDependencySet(),  # noqa: B008
) -> None:
    """Make the task require the ``prerequisite`` task, in the same org.

    A dependency is information only, unless it ``gates`` (ADR 0028): a
    ``queued`` task then becomes ``held`` until the prerequisite closes
    with a ``done_*`` outcome. Each task gets a ``dependency.added``
    event; an archived task gets none. When the dependency exists with
    the same ``gates`` value, nothing changes; with another value, the
    value changes.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``: both tasks are archived.
            ``ticket_started``: ``gates``, the task is not ``queued``
            or ``held``, and the dependency does not gate already.
            ``gate_cycle``: ``gates``, and the prerequisite waits on
            the task through gates.
        422: The two tasks are the same.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    with relation_errors():
        await store.add_dependency(
            org_id,
            short_id.upper(),
            prerequisite.upper(),
            request_actor(auth),
            gates=data.gates,
        )


@tickets_router.delete('/{short_id}/requires/{prerequisite}', status_code=204)
async def remove_agent_task_dependency(
    org_id: OrgId,
    short_id: str,
    prerequisite: str,
    store: tickets.Store,
    auth: ManagingPerson,
) -> None:
    """Remove the dependency of the task on the ``prerequisite`` task.

    Each task gets a ``dependency.removed`` event with the removed row;
    an archived task gets none. A ``held`` task that no other gate holds
    is released. When there is no such dependency, nothing changes.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``: both tasks are archived.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    with relation_errors():
        await store.remove_dependency(
            org_id, short_id.upper(), prerequisite.upper(), request_actor(auth)
        )


@tickets_router.put('/{short_id}/parent', status_code=204)
async def set_agent_task_parent(
    org_id: OrgId,
    short_id: str,
    data: TicketParentSet,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> None:
    """Move the task, with its descendants, under another task in the
    org, or make it a root (ADR 0028).

    The owner of the task and holders of ``ticket:manage`` can move
    it. A move changes no status, assignee, dependency, or chain. The
    task gets a ``parent.changed`` event with the old and new parent.
    When the parent does not change, nothing changes.

    Raises:
        403: The caller is not a person, or is not the owner and has no
            ``ticket:manage``.
        404: No such task.
        409: ``task_archived``: the log of the task is archived.
            ``parent_cycle``: the task is the new parent or one of its
            ancestors. ``initiative_closed``: the initiative of the new
            parent is done or cancelled. ``gate_open``: the task would
            leave a process before its approval, and the caller has no
            ``initiative:process``.

    """
    user = auth.require_user  # raises 403 for a caller that is not a person
    task = await _get_task(store, org_id, short_id)
    if task['owner'] != user.email:
        await _require_manage(auth)
    with relation_errors(), initiative_errors():
        await store.set_parent(
            org_id,
            task['short_id'],
            data.parent and data.parent.upper(),
            request_actor(auth),
            skip_gates=_skips_gates(auth),
        )


@tickets_router.put('/{short_id}/initiative', response_model=AgentTaskResponse)
async def set_agent_task_initiative(
    org_id: OrgId,
    short_id: str,
    data: TicketInitiativeSet,
    store: tickets.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:manage')),
    ],
) -> dict[str, typing.Any]:
    """Move a ticket, with its descendants, to an initiative, or to no
    initiative (ADR 0038). Its id does not change. Each ticket that moves
    gets an ``initiative.changed`` event. A closed ticket moves too.

    Raises:
        403: The caller is not a member of the org.
        404: No such task.
        409: ``follows_parent``: the ticket has a parent, so it has the
            initiative of its parent. ``initiative_closed``.
            ``gate_open``: the ticket would leave a process before its
            approval, and the caller has no ``initiative:process``.
        422: ``initiative_not_found``.

    """
    with relation_errors(), initiative_errors():
        return await store.set_initiative(
            org_id,
            short_id.upper(),
            data.initiative,
            request_actor(auth),
            skip_gates=_skips_gates(auth),
        )


@tickets_router.get(
    '/{short_id}/projects', response_model=list[AssociatedProject]
)
async def list_agent_task_projects(
    org_slug: str,
    task: ReadableTask,
    db: graph.Pool,
    store: tickets.Store,
    _auth: TaskReader,
) -> list[dict[str, typing.Any]]:
    """List the projects of a task, oldest first.

    The caller needs ``ticket:read``, also the service account of the
    task's agent: the rows show who associated each project.

    A project that is no longer in the org is not ``available``; its
    slug is the slug when it was associated.
    """
    rows = await store.projects(task)
    records = await db.execute(
        _PROJECTS_QUERY,
        {'org_slug': org_slug, 'ids': [row['project_id'] for row in rows]},
        ['id', 'slug', 'name'],
    )
    found = {
        str(graph.parse_agtype(r['id'])): (
            str(graph.parse_agtype(r['slug'])),
            graph.parse_agtype(r['name']),
        )
        for r in records
    }
    for row in rows:
        current = found.get(row['project_id'])
        row['available'] = current is not None
        if current is not None:
            row['project_slug'], row['name'] = current
    return rows


@tickets_router.put('/{short_id}/projects/{project_id}', status_code=204)
async def associate_agent_task_project(
    org_slug: str,
    org_id: OrgId,
    short_id: str,
    project_id: str,
    db: graph.Pool,
    store: tickets.Store,
    auth: ManagingPerson,
) -> None:
    """Associate a project of the org with the task (F13).

    The task gets a ``project.associated`` event. When the project is
    associated, nothing changes.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``.
        422: The project is not in the org.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    [(project_id, slug)] = await project_slugs(db, org_slug, [project_id])
    with relation_errors():
        await store.associate_project(
            org_id, short_id.upper(), project_id, slug, request_actor(auth)
        )


@tickets_router.delete('/{short_id}/projects/{project_id}', status_code=204)
async def dissociate_agent_task_project(
    org_id: OrgId,
    short_id: str,
    project_id: str,
    store: tickets.Store,
    auth: ManagingPerson,
) -> None:
    """Remove a project association from the task.

    The task gets a ``project.dissociated`` event with the removed row.
    A project that is no longer in the org can also be removed. When the
    project is not associated, nothing changes.

    Raises:
        403: The caller is not a person, has no ``ticket:manage``,
            or is not a member of the org.
        404: No such task.
        409: ``task_archived``.

    """
    _ = auth.require_user  # raises 403 for a caller that is not a person
    with relation_errors():
        await store.dissociate_project(
            org_id, short_id.upper(), project_id, request_actor(auth)
        )
