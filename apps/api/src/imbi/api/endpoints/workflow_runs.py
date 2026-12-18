"""Workflow run endpoints (ADR 0021).

A manual run is written ``queued`` in ``workflow_runtime``; imbi-workflows
claims and executes it. Cancel only asks: the engine stops the run
before its next step. A test run walks the graph with the sample output
of each step type and writes nothing.

Run detail reads the step records from Postgres until the archive sweep
moves the run's log to ClickHouse, and from ClickHouse after that
(ADR 0021, Run history).

The two email routes are for the engine only. imbi-api holds the email
client, so the engine asks it to send what a run recorded: the input of
a running email step, or the failure notice of a failed run. Both take
an ``Idempotency-Key``, so a repeat after a crash sends nothing twice.
The Slack route is the same for a running ``slack`` step: imbi-api
holds the bot token.

The two agent task routes are for the engine only too. They make,
read, and cancel the agent task of a running ``agent`` step (ADR 0021,
Agent tasks from workflows). The two run workflow routes start and
cancel the child run of a running ``run_workflow`` step.

The HTTP request route sends the request of a running ``http`` step.
imbi-api holds the secret of the step, and reads which secrets the step
may use from the run's pinned version, not from the engine.

The side-effect routes let an operator (``workflow:recover``) find the
calls that started and did not finish, resolve each one, and retry its
step (ADR 0021, unknown-outcome reconciliation). The step retry route
lets the operator run a failed agent step again, with a new task.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``): see :mod:`imbi.api.auth.organizations`.
"""

import asyncio
import contextlib
import datetime
import logging
import math
import re
import typing
import uuid
from collections import abc

import aiohttp
import fastapi
import httpx
import psycopg
import pydantic
from slack_sdk import errors as slack_errors
from slack_sdk.web import async_client as slack_client

from imbi.api import email, harness, secret_broker, swarms, workflows
from imbi.api import settings as api_settings
from imbi.api import tickets as ticket_store
from imbi.api.auth import organizations, permissions
from imbi.api.email import client as email_client
from imbi.api.email import templates as email_templates
from imbi.api.endpoints import agents as agents_api
from imbi.api.endpoints import project_deployments, tickets
from imbi.api.endpoints import swarms as swarms_api
from imbi.api.plugins.resolution import ResolvedCapability
from imbi.api.secret_broker import broker as secrets_broker
from imbi.api.secret_broker import providers as secret_providers
from imbi.api.swarms import service as swarm_service
from imbi.api.tickets import owners, stages
from imbi.api.tickets import store as ticket_rows
from imbi.api.workflows import (
    http_calls,
    manual,
    memory_steps,
    ticket_steps,
    ticket_trigger,
)
from imbi.api.workflows import tickets as workflow_tickets
from imbi.common import email as common_email
from imbi.common import graph, lifespan, slack_threads, valkey
from imbi.common.auth import permissions as common_permissions
from imbi.common.plugins.base import DeploymentRun
from imbi.common.workflows import graph as wf
from imbi.common.workflows import history, registry, validation, walk
from imbi.common.workflows.registry import agent as agent_step
from imbi.common.workflows.registry import assign_ticket as assign_step
from imbi.common.workflows.registry import create_ticket as create_step
from imbi.common.workflows.registry import email as email_step
from imbi.common.workflows.registry import get_ticket as get_step
from imbi.common.workflows.registry import http as http_step
from imbi.common.workflows.registry import memory_edit as edit_memory_step
from imbi.common.workflows.registry import memory_read as read_memory_step
from imbi.common.workflows.registry import run_swarm as run_swarm_step
from imbi.common.workflows.registry import run_workflow as run_workflow_step
from imbi.common.workflows.registry import slack as slack_step
from imbi.common.workflows.registry import (
    slack_message,
    ticket_commented,
    ticket_fields_changed,
    ticket_labels_changed,
    ticket_state_changed,
)
from imbi.common.workflows.registry import update_ticket as update_step

LOGGER = logging.getLogger(__name__)

OrgId = organizations.MemberOrgId

RunStatus = typing.Literal[
    'queued',
    'running',
    'succeeded',
    'failed',
    'cancelled',
    'timed_out',
    'skipped',
]


# --- Schemas -----------------------------------------------------------


class RunCreate(pydantic.BaseModel):
    inputs: dict[str, str | int | float | bool] = {}
    trigger: str | None = pydantic.Field(
        default=None,
        description='The id of the trigger node. Defaults to the only '
        'manual trigger.',
    )
    payload: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict,
        description='The trigger payload that the scheduler or the '
        'gateway sends. A person sends inputs.',
    )
    binding: str | None = pydantic.Field(
        default=None,
        description='The trigger binding of the gateway rule that '
        'started a webhook run, or that a Slack message matched.',
    )
    project_id: str | None = pydantic.Field(
        default=None,
        description='The project that the gateway matched to the webhook '
        'delivery. Only a webhook run uses it.',
    )
    actor: str | None = pydantic.Field(
        default=None,
        description='The email of the Imbi user who caused the webhook '
        'delivery, as the gateway resolved it. Only a webhook run uses it.',
    )
    activated_by: str | None = pydantic.Field(
        default=None,
        description='The email of the activator that the Slack bot found '
        'in the private channel of the message. Another person who '
        'activated the workflow since then gets no run.',
    )


class ChildRun(pydantic.BaseModel):
    """The run that a ``run_workflow`` step started."""

    #: The slug of the target workflow.
    workflow: str
    run_id: str


class StepRun(pydantic.BaseModel):
    node_id: str
    node_key: str
    node_type: str
    title: str
    status: walk.Status
    attempt: int
    input: dict[str, typing.Any] | None
    output: dict[str, typing.Any] | None
    error: str | None
    port: int | None
    started_at: datetime.datetime | None
    finished_at: datetime.datetime | None
    child_run: ChildRun | None = pydantic.Field(
        default=None,
        description='The run that a ``run_workflow`` step started, from '
        'its state while it waits and its output after. ``None`` for '
        'other steps, and before the step starts a run.',
    )


class Run(pydantic.BaseModel):
    id: uuid.UUID
    version: int
    trigger_node_id: str
    origin_kind: str
    origin_id: str
    origin: dict[str, typing.Any] = pydantic.Field(
        description='The scheduler task id, the webhook id and delivery '
        'id, the person, or the run and step that started a ``workflow`` '
        'run.'
    )
    payload: dict[str, typing.Any]
    status: RunStatus
    error: str | None
    cancel_requested: bool
    created_at: datetime.datetime
    started_at: datetime.datetime | None
    closed_at: datetime.datetime | None
    log_archived_at: datetime.datetime | None
    dedupe_key: str | None = pydantic.Field(
        description="The workflow's dedupe key filled with the payload.",
    )
    duplicate_of: uuid.UUID | None = pydantic.Field(
        description='For a ``skipped`` run: the earlier run with the same '
        'dedupe key.',
    )


#: Why a run failed, as :func:`_reason` gives it.
_REASON = pydantic.Field(
    default=None,
    description='For a failed or timed-out run: the reason of the '
    'agent task of the failed step, else the error of the step, the '
    'error of the run, or the status. ``None`` for other runs.',
)


class RunDetail(Run):
    steps: list[StepRun]
    reason: str | None = _REASON


class RunFailure(pydantic.BaseModel):
    """The failed step of a run that finished last.

    ``task_id``, ``outcome``, ``reason``, and ``summary`` come from the
    agent task of an ``agent`` step. ``reason`` and ``summary`` are
    ``None`` for a caller who cannot read agent tasks, and ``error``
    has only its code.
    """

    node_key: str
    title: str
    node_type: str
    attempt: int
    error: str | None
    task_id: str | None = None
    outcome: str | None = None
    reason: str | None = None
    summary: str | None = None


class AttentionRun(Run):
    workflow_slug: str
    workflow_name: str
    reason: typing.Literal['failed', 'stuck']
    worker_id: str | None
    lease_expires_at: datetime.datetime | None
    failure: RunFailure | None = pydantic.Field(
        default=None,
        description='The failed step that finished last. ``None`` for a '
        'stuck run, when no step failed (a timeout), or when the archived '
        'step records are not available.',
    )


class OrgRun(Run):
    workflow_slug: str
    workflow_name: str
    stuck: bool
    failure: RunFailure | None = pydantic.Field(
        description='``None`` when the run did not fail, when no step '
        'failed (a timeout), or when the archived step records are not '
        'available.'
    )
    reason: str | None = _REASON


class OrgRunCount(pydantic.BaseModel):
    """How many runs of a workflow have one origin kind and status and,
    for a failed or timed-out run, one failure."""

    workflow_slug: str
    workflow_name: str
    origin_kind: str
    status: RunStatus
    stuck: bool
    reason: str | None = _REASON
    outcome: str | None = pydantic.Field(
        default=None,
        description='The agent task outcome of the failed step.',
    )
    title: str | None = pydantic.Field(
        default=None, description='The title of the failed step.'
    )
    count: int
    last: datetime.datetime = pydantic.Field(
        description='When the newest of the runs was made.'
    )


class StaleSideEffect(pydantic.BaseModel):
    """A side effect of a run that started and did not finish."""

    key: str
    action: str
    created_at: datetime.datetime
    run_id: uuid.UUID
    run_status: RunStatus
    run_error: str | None
    workflow_slug: str
    workflow_name: str
    #: The step that made the call. ``None`` for a failure notice.
    node_key: str | None
    #: The step's parameters (the project, environment, and version of a
    #: deployment). ``None`` when the step rows are archived.
    step_input: dict[str, typing.Any] | None
    #: The step can run again after the key is resolved.
    retryable: bool


class SideEffectResolve(pydantic.BaseModel):
    key: str
    resolution: typing.Literal['clear', 'mark_done'] = pydantic.Field(
        description='``clear`` deletes the key, so a repeat of the call '
        'acts again. ``mark_done`` records that the call acted, so a '
        'repeat does not act. A deployment marked done with no '
        '``deployment_run_id`` cannot be retried: Imbi does not know its '
        'deployment run.'
    )
    retry: bool = pydantic.Field(
        default=False,
        description='Open the run again and run the step again.',
    )
    deployment_run_id: str | None = pydantic.Field(
        default=None,
        description='With ``mark_done`` on a deployment: the run, from '
        '``GET side-effects/deployments``, that the operator confirmed. '
        'Imbi stores it as the result of the call, so a retried step '
        'follows that deployment.',
    )


class StepRetry(pydantic.BaseModel):
    note: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=tickets.MAX_TEXT_LENGTH,
        description='What the agent should do differently this time.',
    )


class TestRunCreate(pydantic.BaseModel):
    version: int | None = pydantic.Field(
        default=None, gt=0, description='Defaults to the latest version.'
    )
    trigger: str | None = pydantic.Field(
        default=None, description='A trigger node id. Defaults to the first.'
    )
    ports: dict[str, int] = pydantic.Field(
        default_factory=dict,
        description='The port that a branching node takes, by node id. '
        'Defaults to its first port.',
    )


class TestRunStep(pydantic.BaseModel):
    node_id: str
    key: str
    type: str
    title: str
    output: dict[str, typing.Any]
    port: int
    port_name: str


class TestRunResult(pydantic.BaseModel):
    steps: list[TestRunStep]
    skipped: list[str]


class EmailResult(pydantic.BaseModel):
    #: The addresses that got the message.
    recipients: list[str]
    #: The addresses that a send failed for, after the client's retries.
    failed: list[str] = []


class TicketFailureNoticeResult(pydantic.BaseModel):
    #: The short id of the ticket that started the run.
    ticket: str
    #: Whether the ticket has the comment. ``False``: the ticket was
    #: closed, so it got none.
    commented: bool


class SlackResult(pydantic.BaseModel):
    channel: str
    #: The timestamp of the message. ``None`` when Slack refused it, or
    #: an operator marked an unknown send done.
    ts: str | None = None
    permalink: str | None = None
    #: The Slack error code when Slack refused the message, such as
    #: ``not_in_channel``. Nothing was posted.
    error: str | None = None


class StepAgentTask(agent_step.TicketAttributes):
    """The attributes of :class:`agent_step.TicketAttributes` are set
    when the task is closed."""

    #: The short id, for example ``T-12``.
    task_id: str
    status: str
    outcome: str | None
    reason: str | None
    #: The last message of the agent, when the task is closed.
    summary: str | None
    #: The structured output of the agent, when the task is closed.
    result: dict[str, typing.Any] | None = None


class StepChildRun(pydantic.BaseModel):
    """The child run of a ``run_workflow`` step."""

    #: The slug of the target workflow.
    workflow: str
    run_id: uuid.UUID
    #: The current status of the child run.
    status: RunStatus


# --- Helpers -----------------------------------------------------------

_AGENT_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})-[:BELONGS_TO]->(:Organization {{id: {org}}})
RETURN a.slug AS slug
"""

#: The service account of the engine (``auth/internal_services.py``).
ENGINE_SERVICE_ACCOUNT = workflows.runs.ENGINE_PRINCIPAL

_USER_EMAIL_QUERY: typing.LiteralString = """
MATCH (u:User)-[:MEMBER_OF]->(:Organization {{id: {org}}})
WHERE (u.id = {id} OR u.email = {id}) AND u.is_active
RETURN u.email AS email
"""

_TEAM_EMAILS_QUERY: typing.LiteralString = """
MATCH (u:User)-[:MEMBER_OF]->(t:Team)-[:BELONGS_TO]->
      (:Organization {{id: {org}}})
WHERE t.id = {id} AND u.is_active
RETURN u.email AS email
"""


def _not_found(slug: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=404, detail=f'Workflow {slug!r} not found'
    )


async def _workflow(
    store: workflows.WorkflowStore, org_id: str, slug: str
) -> workflows.Row:
    row = await store.get(org_id, slug)
    if row is None:
        raise _not_found(slug)
    return row


async def _version_graph(
    store: workflows.WorkflowStore, org_id: str, slug: str, version: int
) -> tuple[wf.Graph, wf.Settings]:
    row = await store.version(org_id, slug, version)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Workflow {slug!r} has no version {version}',
        )
    return (
        wf.Graph.model_validate(row['graph']),
        wf.Settings.model_validate(row['settings']),
    )


def _refused(error: manual.Refused) -> fastapi.HTTPException:
    """Return the error of a refused manual start or cancel."""
    if isinstance(error, manual.InvalidInputs):
        return fastapi.HTTPException(status_code=422, detail=error.errors)
    return fastapi.HTTPException(
        status_code=403 if isinstance(error, manual.Forbidden) else 422,
        detail=str(error),
    )


#: The origin kinds that start a manual trigger. A service account is
#: not a member of a team, so its trigger's ``who`` must be ``anyone``.
_MANUAL_ORIGINS = frozenset(
    {tickets.HUMAN_ORIGIN, tickets.SERVICE_ACCOUNT_ORIGIN}
)


async def _service_trigger(
    store: workflows.WorkflowStore,
    workflow: workflows.Row,
    wf_graph: wf.Graph,
    data: RunCreate,
    origin: tickets.TaskOrigin,
) -> wf.Node:
    """Return the schedule, webhook, or Slack message trigger that the
    service names.

    A schedule run must come from the scheduler task that the trigger's
    enabled and synced binding records, so a scheduler task that a
    person made cannot start the workflow. A webhook run must name, from
    its gateway rule, the enabled and synced binding of the trigger on
    that webhook, so a ``start_workflow`` rule that a person made cannot
    start it. A Slack message run must name the enabled and synced
    binding of the trigger.

    Raises:
        403: The scheduler task or the rule is not the binding's.
        409: The active version has no such trigger: the binding is out
            of date (ADR 0021, Triggers). Or the activator is not the
            one that the Slack bot checked.

    """
    if data.activated_by not in (None, workflow['activated_by']):
        # The new activator owns the run, and can read its message.
        raise fastapi.HTTPException(
            status_code=409,
            detail='Another person activated the workflow',
        )
    node = next(
        (
            n
            for n in wf_graph.nodes
            if n.id == data.trigger
            and n.type == origin.kind
            and (
                origin.kind != 'webhook'
                or n.params.get('webhook_id') == origin.id
            )
        ),
        None,
    )
    if node is None:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'The active version has no such {origin.kind} trigger',
        )
    allowed = any(
        b['node_id'] == node.id
        and b['type'] == origin.kind
        and b['enabled']
        and b['sync_state'] == 'synced'
        # A Slack message binding has no target.
        and (origin.kind == slack_message.TYPE or b['target_id'] == origin.id)
        and (origin.kind == 'schedule' or str(b['id']) == data.binding)
        for b in await store.bindings(workflow['id'])
    )
    if not allowed:
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'origin_forbidden',
                'message': f'The {origin.kind} {origin.id!r} does not '
                'name the enabled, synced binding of this trigger',
            },
        )
    return node


async def _run(
    runs: workflows.RunStore, workflow: workflows.Row, run_id: uuid.UUID
) -> workflows.Row:
    row = await runs.get(workflow['id'], run_id)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} not found'
        )
    return row


async def _recipients(
    db: graph.Graph, org_id: str, to: list[email_step.Recipient]
) -> list[str]:
    """Return the emails of org users and team members, in order.

    Only Imbi users and teams of the organization: never an address
    that a workflow names itself (ADR 0021).
    """
    found: list[str] = []
    for recipient in to:
        query = (
            _USER_EMAIL_QUERY
            if recipient.kind == 'user'
            else _TEAM_EMAILS_QUERY
        )
        for record in await db.execute(
            query, {'org': org_id, 'id': recipient.id}, ['email']
        ):
            address = str(graph.parse_agtype(record['email']))
            if address not in found:
                found.append(address)
    return found


Mailer = tuple[email_client.EmailClient, email_templates.TemplateManager]


def _email_client(context: lifespan.InjectLifespan) -> Mailer:
    # Imported here: imbi.api.email imports the lifespans, which import
    # the endpoints, so a module-level import is circular.
    from imbi.api import lifespans

    return context.get_state(lifespans.email_hook)


async def _send(
    mailer: Mailer,
    org_id: str,
    to: list[str],
    content: common_email.EmailContent,
) -> dict[str, typing.Any]:
    """Send to every address, and report which sends failed.

    A failure does not stop the others, and the result is stored with
    the idempotency key: a repeat returns it and sends nothing again.
    """
    sent: list[str] = []
    failed: list[str] = []
    for address in to:
        audit = await email.send_content_email(
            *mailer,
            to_email=address,
            content=content,
            organization_id=org_id,
            template_name='workflow',
        )
        (failed if audit.status == 'failed' else sent).append(address)
    return {'recipients': sent, 'failed': failed}


def _slack_token() -> str:
    return api_settings.get_slack_settings().bot_token.get_secret_value()


#: Errors of a call to Slack that may come after Slack posted.
_SLACK_TRANSPORT_ERRORS = (
    slack_errors.SlackClientError,
    aiohttp.ClientError,
    TimeoutError,
)

#: Slack errors that can come after part of the call succeeded, so
#: the message may be posted: treated as a transport error.
_SLACK_AMBIGUOUS = frozenset(
    {'fatal_error', 'internal_error', 'request_timeout', 'service_unavailable'}
)

# slack_sdk's AsyncWebClient is only loosely typed (``**kwargs`` and
# untyped responses), so it is Any here, as in imbi-slackbot.
SlackClient = typing.Any


#: Seconds that each call to Slack may take. The post and the
#: permalink together stay well under the engine's 60-second timeout.
_SLACK_TIMEOUT = 20
_SLACK_PERMALINK_TIMEOUT = 5.0
_HTTP_SERVER_ERROR = 500
_HTTP_TOO_MANY_REQUESTS = 429


def _slack_refusal(error: slack_errors.SlackApiError) -> str | None:
    """Return the code of a refusal that posted nothing, or ``None``.

    A ``429`` is ``ratelimited`` with or without a code. ``None`` when
    Slack may have posted: a 5xx (slack_sdk gives a 5xx
    with an HTML body no error code), a missing code, or a code in
    :data:`_SLACK_AMBIGUOUS`. On a body that is not JSON, slack_sdk
    passes the raw HTTP response, which has no ``get``.
    """
    response: SlackClient = error.response
    status = getattr(response, 'status_code', None)
    if status == _HTTP_TOO_MANY_REQUESTS:
        return 'ratelimited'
    if isinstance(status, int) and status >= _HTTP_SERVER_ERROR:
        return None
    get = getattr(response, 'get', None)
    code: typing.Any = get('error') if callable(get) else None
    if not code or code in _SLACK_AMBIGUOUS:
        return None
    return str(code)


async def _post_slack(
    token: str, channel: str, text: str, thread_ts: str | None = None
) -> SlackResult:
    """Post ``text`` to ``channel``, then ask for its permalink.

    With ``thread_ts``, the message is a reply in the thread of the
    message that has this timestamp.

    The client does not retry: a retry after a lost response could post
    the message two times. A refusal from Slack posted nothing, so it is
    a result with ``error``, except ``ratelimited``: a ``429`` releases
    the key, and the engine tries again. A transport error, or a Slack
    answer that may come after it posted (:func:`_slack_refusal`), is a
    ``502`` and the idempotency key stays.
    """
    client: SlackClient = slack_client.AsyncWebClient(
        token=token, timeout=_SLACK_TIMEOUT, retry_handlers=[]
    )
    try:
        posted = await client.chat_postMessage(
            channel=channel,
            text=text,
            thread_ts=thread_ts,
            unfurl_links=False,
        )
    except slack_errors.SlackApiError as e:
        refusal = _slack_refusal(e)
        if refusal == 'ratelimited':
            raise fastapi.HTTPException(
                status_code=429, detail={'error': 'slack_ratelimited'}
            ) from None
        if refusal is not None:
            return SlackResult(channel=channel, error=refusal)
        raise fastapi.HTTPException(
            status_code=502, detail={'error': 'slack_unreachable'}
        ) from None
    except _SLACK_TRANSPORT_ERRORS:
        raise fastapi.HTTPException(
            status_code=502, detail={'error': 'slack_unreachable'}
        ) from None
    ts = str(posted['ts'])
    channel = str(posted.get('channel') or channel)
    return SlackResult(
        channel=channel,
        ts=ts,
        permalink=await _slack_permalink(client, channel, ts),
    )


async def _slack_permalink(
    client: SlackClient, channel: str, ts: str
) -> str | None:
    """Return the permalink of a message, or ``None``: the message is
    posted, so a failure here does not fail the step."""
    try:
        found = await asyncio.wait_for(
            client.chat_getPermalink(channel=channel, message_ts=ts),
            _SLACK_PERMALINK_TIMEOUT,
        )
    except _SLACK_TRANSPORT_ERRORS:
        return None
    permalink: typing.Any = found.get('permalink')
    return str(permalink) if permalink else None


async def _require_engine(
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> permissions.AuthContext:
    if (
        auth.service_account is None
        or auth.service_account.slug != ENGINE_SERVICE_ACCOUNT
    ):
        raise fastapi.HTTPException(
            status_code=403, detail='Only imbi-workflows can call this'
        )
    return auth


async def _agent_step(
    runs: workflows.RunStore,
    workflow: workflows.Row,
    run_id: uuid.UUID,
    node_id: str,
) -> tuple[workflows.Row, workflows.Row, tickets.TaskOrigin, str]:
    """Return the run, its agent step, and the origin and key of its task.

    The task has the root origin of the run, and its origin record
    names the run and the node (ADR 0021). The key is
    ``<run_id>:<node_key>``, as for every side effect of a step, and
    ``<run_id>:<node_key>:r<n>`` after operator retry ``n``
    (:func:`_task_key`).

    Raises:
        404: No such run or step.
        409: The step is not an agent step.

    """
    run = await _run(runs, workflow, run_id)
    step = next(
        (s for s in await runs.steps(run_id) if s['node_id'] == node_id),
        None,
    )
    if step is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} has no step {node_id!r}'
        )
    if step['node_type'] != 'agent':
        raise fastapi.HTTPException(
            status_code=409, detail=f'Step {node_id!r} is not an agent step'
        )
    origin = tickets.TaskOrigin(
        run['origin_kind'],
        run['origin_id'],
        {
            **run['origin'],
            'kind': run['origin_kind'],
            'workflow_run_id': str(run_id),
            'node_key': step['node_key'],
        },
    )
    return (
        run,
        step,
        origin,
        _task_key(run_id, step['node_key'], step['task_attempt']),
    )


def _task_key(run_id: uuid.UUID, node_key: str, attempt: int) -> str:
    """Return the key of the task of an agent step, or of the child run
    of a ``run_workflow`` step, for an attempt."""
    return f'{run_id}:{node_key}' + (f':r{attempt}' if attempt else '')


async def _task_description(
    tasks: ticket_rows.TicketStore,
    org_id: str,
    origin: tickets.TaskOrigin,
    run_id: uuid.UUID,
    step: workflows.Row,
    instruction: str,
) -> str:
    """Return the description of the task of an agent step.

    After an operator retry, it adds what happened to the task of the
    attempt before, and the note of the operator, as a ticket retry
    does (:func:`tickets.retry_description`).
    """
    attempt: int = step['task_attempt']
    if not attempt:
        return instruction
    earlier = await tasks.find_by_idempotency_key(
        org_id,
        origin.kind,
        origin.id,
        _task_key(run_id, step['node_key'], attempt - 1),
    )
    state: dict[str, typing.Any] = step['state'] or {}
    note: str | None = state.get('retry_note')
    by: str = state.get('retry_by', '')
    if earlier is None or earlier['status'] != 'closed':
        # A person deleted the earlier task, or its cancel failed and it
        # has no outcome yet: the note still goes in.
        return (
            f'{instruction}\n\n## Note from {by}\n\n{note}'
            if note
            else instruction
        )
    return tickets.retry_description(
        {**earlier, 'description': instruction},
        await tasks.last_agent_turn(earlier),
        note,
        by,
    )


async def _step_owner(
    db: graph.Graph,
    org_slug: str,
    run: workflows.Row,
    step: workflows.Row,
    ticket_owner: str | None = None,
    agent_id: str | None = None,
) -> str | None:
    """Return the owner of the task of an agent step, or ``None``.

    The person who activated the workflow is the authority for its
    runs: ``None`` when they can no longer make agent tasks in the org,
    so that removing their permission stops the workflow. The person of
    the run's origin (``origin['user']``) owns the tasks when they can
    also make agent tasks: the person who started a manual run, or the
    person who caused a webhook delivery, as the gateway resolved them.
    Otherwise the service account of the agent ``agent_id`` owns them,
    when it can make agent tasks, else the activator. With no
    ``agent_id`` (a ticket for a person), the activator owns them.

    ``ticket_owner`` is the owner of the ticket whose change or
    comment started the run (see :func:`_ticket_owner`): a ticket
    trigger records no ``origin['user']``, so the ticket's owner is the
    person of the run. They own the task when they can make agent
    tasks, so that the agent's requests, and its hand-offs to its
    owner, reach the person whose ticket the run works. Otherwise the
    rules of any other run apply.

    An operator who retried the step with a note owns its task: the
    agent acts on the note as the person who wrote it, never as another
    person. ``None`` when the operator can no longer make agent tasks.
    """
    activator: str = run['activated_by']
    if not await tickets.may_create(db, org_slug, activator):
        return None
    state: dict[str, typing.Any] = step['state'] or {}
    operator: str | None = state.get('retry_by')
    if operator:
        return (
            operator
            if await tickets.may_create(db, org_slug, operator)
            else None
        )
    if ticket_owner and await tickets.may_create(db, org_slug, ticket_owner):
        return ticket_owner
    origin: dict[str, typing.Any] = run['origin'] or {}
    person: str | None = origin.get('user')
    if person and (
        person == activator or await tickets.may_create(db, org_slug, person)
    ):
        return person
    if agent_id:
        account = await agents_api.service_account_slug(db, agent_id)
        if account and await tickets.may_create(db, org_slug, account):
            return account
    return activator


async def _ticket_owner(
    tasks: ticket_rows.TicketStore, org_id: str, run: workflows.Row
) -> str | None:
    """Return the owner of the ticket whose change or comment started
    ``run``, else ``None``.

    A comment counts only when its author is the ticket's owner, and a
    change only when no person made it (a workflow, an agent, or the
    system): the change records no actor, so a person's change could be
    another person's. A run that another person started cannot make a
    person own a task they did not ask for. The service account of an
    agent does not count: it owns only the tickets of its own agent.
    """
    if run['origin_kind'] not in ticket_trigger.KINDS:
        return None
    origin: dict[str, typing.Any] = run['origin'] or {}
    short_id: str | None = origin.get('task_id')
    if not short_id:
        return None
    if run['origin_kind'] == ticket_trigger.COMMENT_KIND:
        payload: dict[str, typing.Any] = run['payload'] or {}
        author = str(payload.get('author') or '')
    elif origin.get('by_person'):
        return None
    else:
        author = None
    ticket = await tasks.get(org_id, short_id)
    if ticket is None or not owners.is_person(ticket['owner']):
        return None
    owner = str(ticket['owner'])
    if author is not None and owner.casefold() != author.casefold():
        return None
    return owner


async def _pinned_params(
    store: workflows.WorkflowStore,
    org_id: str,
    slug: str,
    run: workflows.Row,
    step: workflows.Row,
) -> dict[str, typing.Any]:
    """Return the params of the node of ``step`` in the run's version,
    as saved: run input cannot change them."""
    wf_graph, _ = await _version_graph(store, org_id, slug, run['version'])
    # The step of an item of a for_each step has the params of its node.
    node_id = walk.node_of(step['node_id'], wf_graph)
    node = next((n for n in wf_graph.nodes if n.id == node_id), None)
    return node.params if node is not None else {}


def _trigger_project(run: workflows.Row) -> str:
    """Return the project of ``{{ trigger.project }}``: the project in
    the run's origin, which only the gateway sets.

    Raises:
        422: ``trigger_project_missing``: the origin has no project.

    """
    origin: dict[str, typing.Any] = run['origin'] or {}
    project: str | None = origin.get('project_id')
    if not project:
        raise fastapi.HTTPException(
            status_code=422, detail={'error': 'trigger_project_missing'}
        )
    return project


class _PinnedIds(typing.NamedTuple):
    agent_id: str
    project_id: str | None
    #: The short id of the parent ticket.
    parent_ticket: str | None


async def _pinned_agent_ids(
    store: workflows.WorkflowStore,
    org_id: str,
    slug: str,
    run: workflows.Row,
    step: workflows.Row,
) -> _PinnedIds:
    """Return the agent id, project, and parent ticket of the step in
    the run's version.

    The agent comes from the pinned version, so run input cannot choose
    it. A pinned :data:`agent_step.TRIGGER_PROJECT` is the project in
    the run's origin, which only the gateway sets. Any other pinned
    reference, such as the output of an earlier agent step, is the
    value that the engine rendered into the step input: a project id or
    slug, which :func:`tickets.make_task` checks is in the org. A
    pinned parent ticket reference is also the rendered value: a short
    id, which :func:`step_agent_task` reads in the org of the run.

    Raises:
        422: ``agent_params_not_literal``: the agent id is a template.
            ``trigger_project_missing``: the run's origin has no project.
            ``project_not_rendered``: the rendered project is empty, not
            a string, or still a template.
            ``parent_ticket_not_rendered``: the rendered parent ticket
            is not empty and not a short id.

    """
    params = await _pinned_params(store, org_id, slug, run, step)
    agent_id, project_id = params.get('agent_id'), params.get('project_id')
    if not isinstance(agent_id, str) or _is_template(agent_id):
        raise fastapi.HTTPException(
            status_code=422, detail={'error': 'agent_params_not_literal'}
        )
    if project_id == agent_step.TRIGGER_PROJECT:
        project_id = _trigger_project(run)
    elif isinstance(project_id, str) and _is_template(project_id):
        step_input: dict[str, typing.Any] = step['input'] or {}
        rendered = step_input.get('project_id')
        project_id = rendered.strip() if isinstance(rendered, str) else ''
        if not project_id or _is_template(project_id):
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'project_not_rendered'}
            )
    return _PinnedIds(
        agent_id, project_id, _parent_ticket(params, step['input'] or {})
    )


#: A rendered parent ticket: a short id, as ``slack_step.TICKET`` takes.
_SHORT_ID = re.compile(slack_step.SHORT_ID)


def _parent_ticket(
    pinned: dict[str, typing.Any], step_input: dict[str, typing.Any]
) -> str | None:
    """Return the parent ticket of an agent step, or ``None``.

    A literal comes from the pinned version. A reference is the value
    that the engine rendered into the step input. A reference that
    rendered to nothing is no parent.

    Raises:
        422: ``parent_ticket_not_rendered``: the reference rendered to
            a value that is not a short id.

    """
    value = pinned.get('parent_ticket')
    if not isinstance(value, str) or not value:
        return None
    if _is_template(value):
        value = step_input.get('parent_ticket')
        if value is None or value == '':
            return None
    if not isinstance(value, str) or not _SHORT_ID.fullmatch(value):
        raise fastapi.HTTPException(
            status_code=422, detail={'error': 'parent_ticket_not_rendered'}
        )
    return value


def _is_template(value: str) -> bool:
    return '{{' in value or '{%' in value


def _made_by_step(
    task: dict[str, typing.Any], run_id: uuid.UUID, node_key: str
) -> bool:
    """Return whether the agent step of ``run_id`` made ``task``.

    A person can make a task with the same origin and key first. Only
    this route writes ``workflow_run_id`` in an origin record.
    """
    origin: dict[str, typing.Any] = task['origin'] or {}
    return (
        origin.get('workflow_run_id') == str(run_id)
        and origin.get('node_key') == node_key
    )


def _task_key_conflict() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': 'task_key_conflict'}
    )


def _can_read_tasks(auth: permissions.AuthContext) -> bool:
    return auth.is_admin or common_permissions.holds(
        'ticket:read', auth.permissions
    )


#: The payload keys of a ticket-started run that a caller without
#: ``ticket:read`` can see: what changed, not what the ticket says or
#: who works on it. An allowlist, so a field added to the trigger
#: output stays hidden until it is listed here.
_TICKET_PAYLOAD_PUBLIC = frozenset(
    {'task_id', 'agent_id', 'outcome', 'from_state', 'to_state', 'status'}
)


#: The step types whose output holds ticket content.
_TICKET_STEPS = frozenset(
    {
        agent_step.STEP.type,
        get_step.STEP.type,
        update_step.STEP.type,
        create_step.STEP.type,
    }
)


#: The step types whose input or output holds memory content.
_MEMORY_STEPS = frozenset(
    {read_memory_step.STEP.type, edit_memory_step.STEP.type}
)


def _can_read_memory(auth: permissions.AuthContext) -> bool:
    return auth.is_admin or common_permissions.holds(
        'memory:read', auth.permissions
    )


def _without_ticket(output: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {k: v for k, v in output.items() if k in _TICKET_PAYLOAD_PUBLIC}


_ERROR_CODE = re.compile(r'[a-z][a-z0-9_]*')


def _error_code(error: str | None) -> str | None:
    """Return the code of ``error``: the text before the first ``:`` or
    whitespace. Return ``None`` when that text is not a snake_case code.
    """
    code = re.split(r'[:\s]', error or '', maxsplit=1)[0]
    return code if _ERROR_CODE.fullmatch(code) else None


def _run_for(
    auth: permissions.AuthContext,
    run: dict[str, typing.Any],
    steps: list[dict[str, typing.Any]] | None = None,
) -> dict[str, typing.Any]:
    """Return ``run`` without agent task content, for a caller who
    cannot read agent tasks.

    A run that a closed task started, or that has an agent,
    ``get_ticket``, ``update_ticket``, or ``create_ticket`` step, can
    hold task content in any value that a template rendered. For such
    a run, set the dedupe and concurrency keys to ``None``, remove
    the ``input`` and ``output`` of each of ``steps``, and keep only
    the code of the run and step errors. Keep only the keys in
    :data:`_TICKET_PAYLOAD_PUBLIC` in the payload of a run that a task
    started. A ``workflow`` run counts as one with agent
    ticket content, and its payload is removed: an earlier step of the
    parent run rendered it. The keys come only
    from the payload (:func:`validation.dedupe_key`), so a list
    without ``steps`` cannot show the content of an agent step. The
    run error can, and a list cannot see the agent steps, so a list
    keeps only the code of the run error of each run.

    A run with a ``memory_read`` or ``memory_edit`` step holds memory
    content: for a caller without ``memory:read``, remove the same
    values. The payload stays, because it comes from the trigger. A
    list cannot see the memory steps, so for such a caller a list
    keeps only the code of the run error of each run.
    """
    found = list(steps or [])
    from_task = run['origin_kind'] in (
        ticket_state_changed.TYPE,
        ticket_commented.TYPE,
        ticket_fields_changed.TYPE,
        ticket_labels_changed.TYPE,
        # The retired closed-ticket trigger kinds (ADR 0028).
        'task_completed',
        'ticket_closed',
    )
    child = run['origin_kind'] == workflows.runs.CHILD_KIND
    task_content = (
        from_task
        or child
        or any(s['node_type'] in _TICKET_STEPS for s in found)
    )
    can_read_tasks = _can_read_tasks(auth)
    memory_content = not _can_read_memory(auth) and any(
        s['node_type'] in _MEMORY_STEPS for s in found
    )
    if not memory_content and (
        can_read_tasks or (steps is not None and not task_content)
    ):
        if steps is not None:
            return {**run, 'steps': found}
        # A list cannot see the memory steps: keep only the code of the
        # run error for a caller without memory:read.
        if _can_read_memory(auth):
            return run
        return {**run, 'error': _error_code(run['error'])}
    hidden = {**run, 'error': _error_code(run['error'])}
    if not task_content and not memory_content:
        return hidden
    hidden |= {'dedupe_key': None, 'concurrency_key': None}
    if from_task and not can_read_tasks:
        hidden['payload'] = _without_ticket(run['payload'])
    elif child and not can_read_tasks:
        hidden['payload'] = {}
    if steps is not None:
        hidden['steps'] = [
            {
                **s,
                'input': None,
                'output': None,
                'error': _error_code(s['error']),
            }
            for s in found
        ]
    return hidden


def _child_run(step: dict[str, typing.Any]) -> dict[str, str] | None:
    """Return the run that a ``run_workflow`` step started, from its
    state, else its output."""
    if step['node_type'] != run_workflow_step.STEP.type:
        return None
    for source in ('state', 'output'):
        found: typing.Any = step.get(source)
        if not isinstance(found, dict):
            continue
        known = typing.cast('dict[str, typing.Any]', found)
        if known.get('workflow') and known.get('run_id'):
            return {
                'workflow': str(known['workflow']),
                'run_id': str(known['run_id']),
            }
    return None


def _step_agent_task(
    task: dict[str, typing.Any], summary: str | None = None
) -> dict[str, typing.Any]:
    return {
        'task_id': task['short_id'],
        'status': task['status'],
        'outcome': task['outcome'],
        'reason': task['outcome_reason'],
        'summary': summary,
        'result': task['structured_output'],
    }


# --- Endpoints ---------------------------------------------------------

workflow_runs_router = fastapi.APIRouter(
    tags=['Workflows'],
)

ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:read')),
]
RunAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:run')),
]
#: The stored result of a deployment that an operator marked done. It
#: has the shape of the deploy response, so a repeat of the key parses.
_DEPLOYMENT_DONE: dict[str, typing.Any] = {
    'run': {'run_id': '', 'status': 'unknown'},
    'plugin_id': '',
    'plugin_slug': '',
    'warning': 'An operator marked this deployment done',
}

RecoverAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:recover')),
]
EngineAuth = typing.Annotated[
    permissions.AuthContext, fastapi.Depends(_require_engine)
]
InjectMailer = typing.Annotated[Mailer, fastapi.Depends(_email_client)]
SlackToken = typing.Annotated[str, fastapi.Depends(_slack_token)]


def _header(name: str) -> typing.Any:
    """Return an optional origin header of at most 200 characters."""
    return fastapi.Header(alias=name, min_length=1, max_length=200)


IdempotencyKey = typing.Annotated[
    str, fastapi.Header(alias='Idempotency-Key', max_length=256)
]


@workflow_runs_router.post('/{slug}/runs', status_code=202, response_model=Run)
async def start_run(
    org_id: OrgId,
    slug: str,
    data: RunCreate,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: RunAuth,
    idempotency_key: typing.Annotated[
        str | None, fastapi.Header(alias='Idempotency-Key', max_length=256)
    ] = None,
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
    slack_message_ref: typing.Annotated[
        str | None,
        fastapi.Header(
            alias='X-Imbi-Slack-Message',
            pattern=r'^[CG][A-Z0-9]{8,}:[0-9]{10}\.[0-9]{6}$',
        ),
    ] = None,
) -> workflows.Row:
    """Start a run of the active version.

    A person, or a service account other than the scheduler, the gateway,
    and the Slack bot (see :func:`tickets.task_origin`), starts a manual
    trigger. Its run
    always starts, as a person's run does. The scheduler starts a schedule
    trigger, the gateway a webhook trigger, and the Slack bot a
    ``slack_message`` trigger, with the origin in
    headers (see :func:`tickets.task_origin`). The idempotency key
    is the ``Idempotency-Key`` header (the scheduler sends its run id),
    or the delivery id for a webhook. A repeat by the same origin
    returns the first run.

    A run that a service starts is written ``skipped``,
    with ``duplicate_of``, when its dedupe key matches a run of the
    workflow made within the dedupe window. For a webhook run of a
    project, only a run of the same project or a run with no project
    counts. A person's run always starts, and its key counts for later
    runs of every project.

    Raises:
        403: The trigger's ``who`` does not include the caller, a person
            or a service account names an origin that it cannot name, or
            the scheduler task is not the one that the trigger's binding
            records.
        404: No such workflow.
        409: The workflow is not active, or its active version has no
            such schedule, webhook, or Slack message trigger.
        422: No such manual trigger, the inputs do not match it,
            ``concurrency_key_missing``, or a schedule or Slack message
            run without an ``Idempotency-Key``.

    """
    origin = tickets.task_origin(
        auth,
        scheduled_task,
        webhook,
        delivery,
        scheduled_by,
        scheduled_org,
        slack_message=slack_message_ref,
        service_accounts=True,
    )
    workflow = await _workflow(store, org_id, slug)
    if workflow['status'] != 'active' or workflow['active_version'] is None:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Workflow {slug!r} is not active'
        )
    wf_graph, settings = await _version_graph(
        store, org_id, slug, workflow['active_version']
    )
    project_id: str | None = None
    by_hand = origin.kind in _MANUAL_ORIGINS
    if by_hand:
        try:
            trigger = manual.manual_trigger(wf_graph, data.trigger)
            await manual.check_who(
                db,
                trigger,
                workflow['owner_team_id'],
                auth.accountable_principal,
                auth.is_admin,
            )
            payload: dict[str, typing.Any] = manual.check_inputs(
                trigger, data.inputs
            )
        except manual.Refused as error:
            raise _refused(error) from error
        origin_id = auth.accountable_principal
    else:
        trigger = await _service_trigger(
            store, workflow, wf_graph, data, origin
        )
        payload, origin_id = data.payload, origin.id
        idempotency_key = delivery or idempotency_key
        if origin.kind == 'webhook' and data.project_id:
            # The gateway calls once for each project that the delivery
            # matches. Each project gets its own run.
            payload = {**payload, 'project': data.project_id}
            origin = origin._replace(
                record={**origin.record, 'project_id': data.project_id}
            )
            idempotency_key = f'{idempotency_key}:{data.project_id}'
            project_id = data.project_id
        if origin.kind == 'webhook' and data.actor:
            # The person who caused the delivery owns the tickets of the
            # run, as the person who starts a manual run does.
            origin = origin._replace(
                record={**origin.record, 'user': data.actor}
            )
        if not idempotency_key:
            # The scheduler sends its run id, the same on every retry of
            # a firing; without it a retry would start a second run.
            raise fastapi.HTTPException(
                status_code=422, detail='Idempotency-Key is required'
            )
    try:
        key = validation.concurrency_key(
            settings, str(workflow['id']), payload
        )
    except ValueError as e:
        # Validation makes a one_per_key workflow declare its key input,
        # and every input is required, but a string input can be empty.
        # A webhook payload can lack the key: it is known only now.
        raise fastapi.HTTPException(
            status_code=422,
            detail=['The input that the concurrency key uses is empty']
            if by_hand
            else {'error': str(e)},
        ) from e
    try:
        row, _created = await runs.create(
            workflows.NewRun(
                organization_id=org_id,
                workflow_id=workflow['id'],
                version=workflow['active_version'],
                trigger_node_id=trigger.id,
                origin_kind=origin.kind,
                origin_id=origin_id,
                origin=origin.record,
                idempotency_key=idempotency_key,
                payload=payload,
                concurrency_key=key,
                activated_by=workflow['activated_by'],
                dedupe_key=validation.dedupe_key(settings, payload),
                dedupe_window_seconds=settings.dedupe_window_seconds,
                skip_duplicate=not by_hand,
                project_id=project_id,
            )
        )
    except workflows.NotActive as e:
        raise fastapi.HTTPException(
            status_code=409, detail=f'Workflow {slug!r} is not active'
        ) from e
    return row


@workflow_runs_router.get('/{slug}/runs', response_model=list[Run])
async def list_runs(
    org_id: OrgId,
    slug: str,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: ReadAuth,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=200)] = 50,
) -> list[workflows.Row]:
    """Return the runs of a workflow, newest first."""
    workflow = await _workflow(store, org_id, slug)
    return [
        _run_for(auth, r) for r in await runs.list_runs(workflow['id'], limit)
    ]


@workflow_runs_router.get('/{slug}/runs/{run_id}', response_model=RunDetail)
async def get_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: ReadAuth,
) -> dict[str, typing.Any]:
    """Return a run with its step records.

    A later step can render agent task content into its ``input`` and
    ``output``. For a run that a closed task started or that has an
    agent step, only a caller who can read agent tasks
    (``ticket:read``) gets the step ``input`` and ``output``, the
    dedupe key, and the ticket attributes of the payload. For a run
    with a memory step, the caller also needs ``memory:read``.

    Raises:
        404: No such workflow or run.
        503: The run's log is archived and ClickHouse is not available.

    """
    workflow = await _workflow(store, org_id, slug)
    row = await _run(runs, workflow, run_id)
    steps = [] if row['log_archived_at'] else await runs.steps(run_id)
    if not steps and row['log_archived_at'] is None:
        # The archive can commit between the two reads and delete the
        # step rows. Read the run again to get its archive state. Keep
        # the first row when the run is not archived: the engine can
        # add a step and set the run error after the step read, and
        # that error must not go out with a step list that is empty.
        again = await _run(runs, workflow, run_id)
        if again['log_archived_at'] is not None:
            row = again
    if row['log_archived_at'] is not None:
        try:
            steps = await history.archived_steps(row)
        except Exception as e:
            raise fastapi.HTTPException(
                status_code=503, detail='The run history is not available'
            ) from e
    steps = [{**s, 'child_run': _child_run(s)} for s in steps]
    run = _run_for(auth, row, steps)
    failed = [s for s in run['steps'] if s['status'] == 'failed']
    last = max(
        failed,
        key=lambda s: (s['finished_at'] is not None, s['finished_at'] or ''),
        default=None,
    )
    output: dict[str, typing.Any] = (
        last['output'] if last and last['node_type'] == 'agent' else None
    ) or {}
    step_error, run_error = last and last['error'], run['error']
    if not _can_read_tasks(auth):
        # The same reason as the list and the counts give this caller.
        step_error, run_error = _error_code(step_error), _error_code(run_error)
    return {
        **run,
        'reason': _reason(
            run['status'],
            last and {'reason': output.get('reason'), 'error': step_error},
            run_error,
        ),
    }


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/cancel', status_code=202, response_model=Run
)
async def cancel_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: RunAuth,
) -> workflows.Row:
    """Ask the engine to stop a run before its next step.

    The caller needs the same ``who`` as the trigger that started the
    run, in the run's pinned version.

    Raises:
        403: The trigger's ``who`` does not include the caller.
        404: No such workflow or run.
        409: The run is closed.

    """
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    wf_graph, _ = await _version_graph(store, org_id, slug, run['version'])
    trigger = next(
        (n for n in wf_graph.nodes if n.id == run['trigger_node_id']), None
    )
    if trigger is not None:
        try:
            await manual.check_who(
                db,
                trigger,
                workflow['owner_team_id'],
                auth.principal_name,
                auth.is_admin,
                'cancel',
            )
        except manual.Forbidden as error:
            raise _refused(error) from error
    elif not auth.is_admin:
        raise fastapi.HTTPException(
            status_code=403, detail='Only admins can cancel this run'
        )
    if not await runs.cancel(run_id):
        raise fastapi.HTTPException(
            status_code=409, detail=f'Run {run_id} is closed'
        )
    return _run_for(auth, await _run(runs, workflow, run_id))


workflow_attention_router = fastapi.APIRouter(
    tags=['Workflows'],
)


@workflow_attention_router.get('/attention', response_model=list[AttentionRun])
async def list_attention_runs(
    org_id: OrgId,
    runs: workflows.Runs,
    auth: ReadAuth,
) -> list[workflows.Row]:
    """Return the failed runs of the last 7 days and the stuck runs.

    A stuck run is open and no engine works on it: see
    :meth:`imbi.api.workflows.RunStore.attention`.
    """
    return await _with_failures(
        org_id, runs, auth, await runs.attention(org_id)
    )


@workflow_attention_router.get('/', response_model=list[OrgRun])
async def list_org_runs(
    org_id: OrgId,
    runs: workflows.Runs,
    auth: ReadAuth,
    days: typing.Annotated[int, fastapi.Query(ge=1, le=90)] = 7,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=1000)] = 500,
    workflow: typing.Annotated[
        str | None, fastapi.Query(description='Only this workflow (slug).')
    ] = None,
) -> list[dict[str, typing.Any]]:
    """Return the runs of every workflow made in the last ``days``
    days, and the stuck runs, newest first.

    A failed or timed-out run has the failed step that finished last.
    Its step records come from Postgres, or from ClickHouse when the
    run's log is archived. When ClickHouse is not available, an archived
    run has no ``failure``.
    """
    found = await _with_failures(
        org_id, runs, auth, await runs.org_runs(org_id, days, limit, workflow)
    )
    return [
        {**r, 'reason': _reason(r['status'], r['failure'], r['error'])}
        for r in found
    ]


@workflow_attention_router.get('/counts', response_model=list[OrgRunCount])
async def count_org_runs(
    org_id: OrgId,
    runs: workflows.Runs,
    auth: ReadAuth,
    days: typing.Annotated[int, fastapi.Query(ge=1, le=90)] = 7,
    workflow: typing.Annotated[
        str | None, fastapi.Query(description='Only this workflow (slug).')
    ] = None,
    search: typing.Annotated[
        str | None,
        fastapi.Query(
            description='Only the runs whose id, workflow name, origin id, '
            'failed step title, task id, or ``reason`` contains this text '
            '(case is ignored).'
        ),
    ] = None,
) -> list[dict[str, typing.Any]]:
    """Count the runs of ``GET /`` with no limit: by workflow, origin
    kind, status, ``stuck``, and the failure of a failed run.

    The ``reason`` of a failed run is the ``reason`` of the run in
    ``GET /``.
    """
    q = (search or '').strip().lower()
    found = await runs.org_run_counts(org_id, days, workflow, by_run=bool(q))
    archived = [str(r['archived_id']) for r in found if r['archived_id']]
    from_archive: dict[str, dict[str, typing.Any]] = {}
    if archived:
        try:
            from_archive = await history.archived_failed_steps(
                org_id, archived
            )
        except Exception:
            LOGGER.exception('Could not read archived failed steps')
    # The counts cannot see the memory steps of a run.
    task_content = _can_read_tasks(auth) and _can_read_memory(auth)
    groups: dict[tuple[typing.Any, ...], dict[str, typing.Any]] = {}
    for row in found:
        archived_id = row.pop('archived_id')
        if archived_id is not None:
            row |= _step_cause(from_archive.get(str(archived_id)))
        step_error = row.pop('step_error')
        run_error = row.pop('error')
        if not task_content:
            row['reason'] = None
            step_error = _error_code(step_error)
            run_error = _error_code(run_error)
        row['reason'] = _reason(
            row['status'],
            {'reason': row['reason'], 'error': step_error},
            run_error,
        )
        run_id, origin_id, task_id = (
            row.pop(k, None) for k in ('id', 'origin_id', 'task_id')
        )
        # The text that the Runs tab searches in a listed run.
        text = (
            run_id,
            row['workflow_name'],
            origin_id,
            row['title'],
            task_id,
            row['reason'],
        )
        if q and q not in ' '.join(str(v or '') for v in text).lower():
            continue
        count, last = row.pop('count'), row.pop('last')
        group = groups.setdefault(
            tuple(row.values()), {**row, 'count': 0, 'last': last}
        )
        group['count'] += count
        group['last'] = max(group['last'], last)
    return list(groups.values())


def _step_cause(step: dict[str, typing.Any] | None) -> dict[str, typing.Any]:
    """Return the columns of :meth:`RunStore.org_run_counts` for the
    failed ``step`` of an archived run."""
    if step is None:
        return dict.fromkeys(
            ('title', 'step_error', 'reason', 'outcome', 'task_id')
        )
    output: dict[str, typing.Any] = (
        step['output']
        if step['node_type'] == 'agent' and step['output']
        else {}
    )
    return {
        'title': step['title'],
        'step_error': step['error'],
        'reason': output.get('reason'),
        'outcome': output.get('outcome'),
        'task_id': output.get('task_id'),
    }


def _reason(
    status: str,
    failure: dict[str, typing.Any] | None,
    error: str | None,
) -> str | None:
    """Return why a run failed: the agent task ``reason`` of its failed
    step, the ``error`` of that step, the run ``error``, or the status.
    Return ``None`` for a run that did not fail. Give the values that
    the caller can see."""
    if status not in ('failed', 'timed_out'):
        return None
    failure = failure or {}
    return next(
        (
            value
            for value in (failure.get('reason'), failure.get('error'), error)
            if value is not None
        ),
        status,
    )


async def _with_failures(
    org_id: str,
    runs: workflows.Runs,
    auth: permissions.AuthContext,
    found: list[workflows.Row],
) -> list[dict[str, typing.Any]]:
    """Return ``found`` for ``auth``, each run with its failed step
    that finished last (``failure``). It is the run's ``failed_step``,
    or for a run closed before that column existed, read in one batch."""
    failed = [
        r
        for r in found
        if r['status'] in ('failed', 'timed_out') and r['failed_step'] is None
    ]
    live = [r['id'] for r in failed if r['log_archived_at'] is None]
    archived = [str(r['id']) for r in failed if r['log_archived_at']]
    steps, from_archive = await asyncio.gather(
        runs.failed_steps(live) if live else _no_steps(),
        history.archived_failed_steps(org_id, archived)
        if archived
        else _no_steps(),
        return_exceptions=True,
    )
    if isinstance(steps, BaseException):
        raise steps
    if isinstance(from_archive, BaseException):
        LOGGER.error(
            'Could not read archived failed steps', exc_info=from_archive
        )
    else:
        steps |= from_archive
    steps |= {
        str(r['id']): r['failed_step'] for r in found if r['failed_step']
    }
    # A list cannot see the memory steps of a run.
    task_content = _can_read_tasks(auth) and _can_read_memory(auth)
    return [
        {
            **_run_for(auth, r),
            'failure': _failure(steps.get(str(r['id'])), task_content),
        }
        for r in found
    ]


async def _no_steps() -> dict[str, dict[str, typing.Any]]:
    return {}


def _failure(
    step: dict[str, typing.Any] | None, task_content: bool
) -> dict[str, typing.Any] | None:
    if step is None:
        return None
    output: dict[str, typing.Any] = (
        step['output']
        if step['node_type'] == 'agent' and step['output']
        else {}
    )
    return {
        'node_key': step['node_key'],
        'title': step['title'],
        'node_type': step['node_type'],
        'attempt': step['attempt'],
        'error': step['error'] if task_content else _error_code(step['error']),
        'task_id': output.get('task_id'),
        'outcome': output.get('outcome'),
        'reason': output.get('reason') if task_content else None,
        'summary': output.get('summary') if task_content else None,
    }


@workflow_attention_router.get(
    '/side-effects', response_model=list[StaleSideEffect]
)
async def list_stale_side_effects(
    org_id: OrgId, runs: workflows.Runs, _: RecoverAuth
) -> list[workflows.Row]:
    """Return the side effects of runs that started and did not finish.

    A repeat of such a key gets ``409 outcome_unknown``, so its step
    fails. Only an operator resolves one; keys never expire (ADR 0021,
    unknown-outcome reconciliation).
    """
    return await runs.stale_side_effects(org_id)


async def _stale_side_effect(
    runs: workflows.RunStore, org_id: str, key: str
) -> workflows.Row:
    found = await runs.stale_side_effects(org_id, key)
    if not found:
        raise fastapi.HTTPException(
            status_code=404, detail='No stale side effect with this key'
        )
    return found[0]


async def _deployment_candidates(
    db: graph.Graph,
    org_slug: str,
    effect: workflows.Row,
    auth: permissions.AuthContext,
) -> tuple[ResolvedCapability, list[DeploymentRun]]:
    """Ask the deployment plugin for the deployments that the call of a
    stale ``deployment`` key can have made.

    The project, environment, and version come from the step's stored
    input. A rollback to ``last_healthy`` or ``previous`` finds its
    version when it runs, so its input has none. The window starts one
    minute before the key, for clock skew between Imbi and the provider.

    Raises:
        409: The key is not a deployment, or its step input does not
            name a project, an environment, and a version.

    """
    params: dict[str, typing.Any] = effect['step_input'] or {}
    project_id, environment, version = (
        params.get(name) for name in ('project_id', 'environment', 'version')
    )
    if effect['node_type'] == 'rollback' and params.get('target') != 'version':
        version = None
    if effect['action'] != 'deployment' or not (
        isinstance(project_id, str)
        and isinstance(environment, str)
        and isinstance(version, str)
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail='The step input of this key does not name a project, '
            'an environment, and a version',
        )
    return await project_deployments.find_deployments(
        db,
        org_slug,
        project_id,
        auth,
        environment=environment,
        ref=version,
        since=effect['created_at'] - datetime.timedelta(minutes=1),
    )


@workflow_attention_router.get(
    '/side-effects/deployments', response_model=list[DeploymentRun]
)
async def find_side_effect_deployments(
    org_slug: str,
    org_id: OrgId,
    key: str,
    db: graph.Pool,
    runs: workflows.Runs,
    auth: RecoverAuth,
) -> list[DeploymentRun]:
    """Return the deployments that a stale ``deployment`` key can have
    made, from the project's deployment plugin.

    Another deploy of the same version and environment at the same time
    also matches, so the operator confirms one (``mark_done`` with
    ``deployment_run_id``) before Imbi stores it. An empty list: the
    plugin found none.

    Raises:
        400: The plugin cannot find deployments.
        404: No stale side effect with the key in the organization.
        409: The key is not a deployment, or its step input is gone.

    """
    effect = await _stale_side_effect(runs, org_id, key)
    _, found = await _deployment_candidates(db, org_slug, effect, auth)
    return found


@workflow_attention_router.post('/side-effects/resolve', status_code=204)
async def resolve_side_effect(
    org_slug: str,
    org_id: OrgId,
    body: SideEffectResolve,
    db: graph.Pool,
    runs: workflows.Runs,
    auth: RecoverAuth,
) -> None:
    """Clear a stale side effect, or mark it done, and retry its step.

    A deployment marked done with a ``deployment_run_id`` stores that
    run as the result of the call, if the plugin still finds it.

    Raises:
        404: No stale side effect with the key in the organization.
        409: The resolution or the retry does not apply to it, or it
            changed.

    """
    effect = await _stale_side_effect(runs, org_id, body.key)
    done = body.resolution == 'mark_done'
    deployment = effect['action'] == 'deployment'
    if body.deployment_run_id is not None and not (done and deployment):
        raise fastapi.HTTPException(
            status_code=409,
            detail='Only a deployment marked done takes a deployment run',
        )
    if body.retry and (
        not effect['retryable']
        or (done and deployment and body.deployment_run_id is None)
    ):
        raise fastapi.HTTPException(
            status_code=409, detail='The step of this key cannot run again'
        )
    response = None
    if body.deployment_run_id is not None:
        resolved, found = await _deployment_candidates(
            db, org_slug, effect, auth
        )
        run = next(
            (r for r in found if r.run_id == body.deployment_run_id), None
        )
        if run is None:
            raise fastapi.HTTPException(
                status_code=409,
                detail='The plugin does not find this deployment run '
                'for the key',
            )
        response = project_deployments.DeploymentTriggerResponse(
            run=run,
            plugin_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
        ).model_dump(mode='json')
    elif done:
        response = _done_response(effect)
    retry = (effect['run_id'], effect['node_id']) if body.retry else None
    if not await runs.resolve_side_effect(body.key, response, retry):
        raise fastapi.HTTPException(
            status_code=409, detail='The side effect or its run changed'
        )


def _done_response(effect: workflows.Row) -> dict[str, typing.Any]:
    """Return the result to store for a call that an operator marked
    done with no deployment run."""
    match effect['action']:
        case 'deployment':
            return _DEPLOYMENT_DONE
        case 'step-slack':
            step_input: dict[str, typing.Any] = effect['step_input'] or {}
            return SlackResult(
                channel=str(step_input.get('channel') or '')
            ).model_dump()
        case _:
            return EmailResult(recipients=[]).model_dump()


async def _running_step(
    store: workflows.WorkflowStore,
    runs: workflows.RunStore,
    org_id: str,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
) -> workflows.Row:
    """Return the step of a run, if it is running.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not running.

    """
    workflow = await _workflow(store, org_id, slug)
    await _run(runs, workflow, run_id)
    step = next(
        (s for s in await runs.steps(run_id) if s['node_id'] == node_id),
        None,
    )
    if step is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} has no step {node_id!r}'
        )
    if step['status'] != 'running':
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running '
            f'{step["node_type"]} step',
        )
    return step


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/email', response_model=EmailResult
)
async def send_step_email(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    mailer: InjectMailer,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Send the message of a running email step. Engine only.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running email step, or
            ``outcome_unknown``: a call with the key did not finish.
        422: No recipient is an active user of the organization.

    A failed send is not an error here: the response lists it in
    ``failed``, and the engine fails the step.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != 'email':
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running email step',
        )
    try:
        params = email_step.Params.model_validate(step['input'])
        # The rendered content: no template is left in ``action_url``.
        content = common_email.EmailContent.model_validate(
            params.model_dump(exclude={'to'})
        )
    except pydantic.ValidationError as err:
        raise fastapi.HTTPException(
            status_code=422,
            detail={'error': 'invalid_email', 'message': str(err)},
        ) from err

    async def call() -> dict[str, typing.Any]:
        to = await _recipients(db, org_id, params.to)
        if not to:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'no_recipients'}
            )
        return await _send(mailer, org_id, to, content)

    return await runs.once(
        auth.principal_name, 'step-email', idempotency_key, call
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/slack', response_model=SlackResult
)
async def send_step_slack(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    token: SlackToken,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Post the message of a running slack step. Engine only.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running slack step, or
            ``outcome_unknown``: a call with the key did not finish.
        422: ``invalid_channel``: the channel is not a Slack channel id,
            or ``invalid_user``: the user is not an email address, or
            ``invalid_thread_ts``: the thread is not a Slack message
            timestamp, or ``ticket_not_found``: the ticket is not a
            task of the organization.
        502: ``slack_unreachable``: the call to Slack failed, and Slack
            may have posted the message.
        503: ``slack_not_configured``: imbi-api has no bot token, or
            ``slack_lookup_failed``: the lookup of the user or of a
            mentioned person failed, and nothing was posted.

    A refusal from Slack is not an error here: the response has its
    code in ``error``, and the engine fails the step. ``no_slack_user``
    is not a failure: the step takes its ``No Slack user`` port.

    Each ``<@email>`` in the text becomes a mention of the person
    (:func:`_with_mentions`). When Slack has no active person for the
    email, or refuses the lookup, the text keeps the bare email, which
    notifies no one. A step with a ``ticket`` shows the ticket
    below the message (see :func:`workflow_tickets.with_ticket_block`).
    A step with a ``user`` sends a direct message
    (:func:`_send_step_slack_user`).

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != 'slack':
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running slack step',
        )
    # Checked before the key is taken: a 5xx inside ``once`` keeps the
    # key, and this one posted nothing.
    if not token:
        raise fastapi.HTTPException(
            status_code=503, detail={'error': 'slack_not_configured'}
        )
    params = slack_step.Params.model_validate(step['input'])
    if params.user is not None:
        if not slack_step.EMAIL.fullmatch(params.user):
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'invalid_user'}
            )
    elif not slack_step.CHANNEL_ID.match(params.channel or ''):
        raise fastapi.HTTPException(
            status_code=422, detail={'error': 'invalid_channel'}
        )
    if params.thread_ts and not slack_step.MESSAGE_TS.fullmatch(
        params.thread_ts
    ):
        raise fastapi.HTTPException(
            status_code=422, detail={'error': 'invalid_thread_ts'}
        )
    # Read before the key is taken too: a failed read posted nothing.
    task: dict[str, typing.Any] | None = None
    if params.ticket:
        task = await tasks.get(org_id, params.ticket)
        if task is None:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'ticket_not_found'}
            )
    # A repeat returns the first result before the lookups, which can
    # differ now (the person left Slack) or fail.
    recorded = await runs.recorded(
        auth.principal_name, 'step-slack', idempotency_key
    )
    if recorded is not None:
        return recorded
    text = await _with_mentions(token, params.text)
    if params.user is not None:
        return await _send_step_slack_user(
            token,
            params.user,
            text,
            task,
            org_slug,
            lambda call: runs.once(
                auth.principal_name, 'step-slack', idempotency_key, call
            ),
        )
    if task is not None:
        text = workflow_tickets.with_ticket_block(text, task, org_slug)

    async def call() -> dict[str, typing.Any]:
        posted = await _post_slack(
            token, params.channel or '', text, params.thread_ts
        )
        return posted.model_dump()

    return await runs.once(
        auth.principal_name, 'step-slack', idempotency_key, call
    )


type _Once = abc.Callable[
    [abc.Callable[[], abc.Awaitable[dict[str, typing.Any]]]],
    abc.Awaitable[dict[str, typing.Any]],
]


async def _send_step_slack_user(
    token: str,
    email: str,
    text: str,
    task: dict[str, typing.Any] | None,
    org_slug: str,
    once: _Once,
) -> dict[str, typing.Any]:
    """Send the message of a slack step to the person ``email``.

    With ``task``, the message goes in the thread of the person for the
    ticket (:mod:`imbi.common.slack_threads`), which the slackbot also
    uses for the handoff messages. A ticket with no thread yet starts
    one, with the ticket block. The lookups are before ``once``: they
    post nothing. A person with no Slack account, or a bot, is the
    ``no_slack_user`` result, and the step takes ``No Slack user``.
    """
    client: SlackClient = slack_client.AsyncWebClient(
        token=token, timeout=_SLACK_TIMEOUT, retry_handlers=[]
    )
    channel = await _direct_channel(client, email)
    if channel is None:
        # Recorded with the key, so a repeat takes the same port when
        # the person joined Slack since.

        async def no_user() -> dict[str, typing.Any]:
            return SlackResult(
                channel='', error=slack_step.NO_SLACK_USER
            ).model_dump()

        return await once(no_user)
    thread = await _ticket_thread(task, email) if task else None
    if thread is not None and thread.channel == channel:
        thread_ts: str | None = thread.ts
    else:
        thread_ts = None
        if task is not None:
            text = workflow_tickets.with_ticket_block(text, task, org_slug)

    async def call() -> dict[str, typing.Any]:
        posted = await _post_slack(token, channel, text, thread_ts)
        if task is not None and posted.ts:
            # A reply keeps the thread for another TTL; a new message
            # starts the thread.
            await _keep_ticket_thread(
                task,
                email,
                slack_threads.Thread(channel, thread_ts or posted.ts),
            )
        return posted.model_dump()

    return await once(call)


async def _with_mentions(token: str, text: str) -> str:
    """Return ``text`` with each ``<@email>`` replaced by a mention of the
    Slack user of the email, or by the bare email when there is no such
    user or Slack refuses the lookup (:func:`_slack_user_id`).

    Raises:
        429: ``slack_ratelimited``.
        503: ``slack_lookup_failed``, retried: nothing was posted.

    """
    emails = set(slack_step.MENTION.findall(text))
    if not emails:
        return text
    client: SlackClient = slack_client.AsyncWebClient(
        token=token, timeout=_SLACK_TIMEOUT, retry_handlers=[]
    )
    user_ids = {
        email: await _slack_user_id(client, email, any_refusal=True)
        for email in emails
    }
    return slack_step.MENTION.sub(
        lambda match: (
            f'<@{user_ids[match[1]]}>' if user_ids[match[1]] else match[1]
        ),
        text,
    )


async def _slack_user_id(
    client: SlackClient, email: str, *, any_refusal: bool = False
) -> str | None:
    """Return the Slack user id of ``email``; ``None`` when there is none,
    or the user is a bot or is deactivated. With ``any_refusal``, a
    refusal from Slack other than a rate limit is ``None`` too.

    Raises:
        429: ``slack_ratelimited``.
        503: ``slack_lookup_failed``, retried: nothing was posted.

    """
    try:
        found = await client.users_lookupByEmail(email=email)
        user: typing.Any = found.get('user') or {}
        user_id = str(user['id'])
    except slack_errors.SlackApiError as error:
        refusal = _slack_refusal(error)
        if refusal == 'users_not_found' or (
            any_refusal and refusal not in (None, 'ratelimited')
        ):
            return None
        raise _lookup_error(error) from None
    except (*_SLACK_TRANSPORT_ERRORS, KeyError):
        raise _lookup_failed() from None
    if user.get('is_bot') or user.get('deleted'):
        return None
    return user_id


async def _direct_channel(client: SlackClient, email: str) -> str | None:
    """Return the direct message channel with the Slack user of
    ``email``; ``None`` when there is none, or the user is a bot or is
    deactivated, so that the step never sends to an agent.

    Raises:
        429: ``slack_ratelimited``.
        503: ``slack_lookup_failed``, retried: nothing was posted.

    """
    user_id = await _slack_user_id(client, email)
    if user_id is None:
        return None
    try:
        opened = await client.conversations_open(users=user_id)
        return str(opened['channel']['id'])
    except slack_errors.SlackApiError as error:
        if _slack_refusal(error) == 'users_not_found':
            return None
        raise _lookup_error(error) from None
    except (*_SLACK_TRANSPORT_ERRORS, KeyError):
        raise _lookup_failed() from None


def _lookup_error(error: slack_errors.SlackApiError) -> fastapi.HTTPException:
    if _slack_refusal(error) == 'ratelimited':
        return fastapi.HTTPException(
            status_code=429, detail={'error': 'slack_ratelimited'}
        )
    return _lookup_failed()


def _lookup_failed() -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=503,
        detail={'error': 'slack_lookup_failed', 'retry': True},
    )


async def _ticket_thread(
    task: dict[str, typing.Any], email: str
) -> slack_threads.Thread | None:
    """Return the thread of ``email`` for ``task``; ``None`` when there
    is none or Valkey fails, so that the message starts a thread."""
    try:
        return await slack_threads.get(
            valkey.get_client(), str(task['id']), email
        )
    except Exception:
        LOGGER.exception(
            'Could not read the Slack thread of %s', task['short_id']
        )
        return None


async def _keep_ticket_thread(
    task: dict[str, typing.Any], email: str, thread: slack_threads.Thread
) -> None:
    """Keep the thread of a message. Best effort: the message is
    posted, and when the thread is lost, the next one starts another
    thread."""
    try:
        await slack_threads.put(
            valkey.get_client(),
            slack_threads.TicketThread(
                ticket_id=str(task['id']),
                short_id=task['short_id'],
                email=email,
                org_id=task['organization_id'],
            ),
            thread,
        )
    except Exception:
        LOGGER.exception(
            'Could not keep the Slack thread of %s', task['short_id']
        )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/assign-ticket',
    response_model=assign_step.Output,
)
async def assign_step_ticket(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Hand the ticket of a running assign_ticket step to the person in
    its role. Engine only.

    A role with nobody in it changes nothing and returns ``assignee``
    ``None``. A ticket that the person has already is not changed. A
    repeat with the same ``Idempotency-Key`` returns the first result
    and changes nothing, so it cannot undo a later hand-off.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running assign_ticket step, or the
            ticket cannot change now (``ticket_closed``,
            ``session_open``, ``chain_pinned``, ``cancel_pending``), or
            the role changed before the hand-off (``roles_changed``), or
            a call with this key started and did not finish
            (``outcome_unknown``).
        422: ``ticket_not_found``: the ticket is not a ticket of the
            organization, or ``assignee_not_member``: the person in the
            role is not in the organization.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != assign_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running assign_ticket step',
        )
    params = assign_step.Params.model_validate(step['input'])

    async def call() -> dict[str, typing.Any]:
        task = await tasks.get(org_id, params.ticket.upper())
        if task is None:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'ticket_not_found'}
            )
        role = ticket_rows.normalize_label(params.role)
        roles = ticket_rows.effective_roles(task)
        email = roles.get(role)
        result: dict[str, typing.Any] = {
            'task_id': task['short_id'],
            'role': role,
            'assignee': email,
        }
        if email is None:
            return result
        try:
            to = await tickets.person_assignee(db, org_slug, email)
        except fastapi.HTTPException as e:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'assignee_not_member'}
            ) from e
        # A ticket that closed after the person got it succeeds too.
        if task['assignee_kind'] == 'person' and task['assignee'] == email:
            return result
        errors: dict[type[Exception], str] = {
            ticket_store.TaskClosed: 'ticket_closed',
            ticket_store.SessionOpen: 'session_open',
            ticket_store.ChainPinned: 'chain_pinned',
            ticket_store.CancelPending: 'cancel_pending',
            ticket_store.RolesChanged: 'roles_changed',
            stages.GateOpen: 'gate_open',
        }
        try:
            # The roles are read again under the lock, so a person who
            # left the role does not get the ticket.
            await tasks.hand_off(
                org_id,
                task['short_id'],
                to,
                ticket_store.Actor('system', auth.principal_name, 'api'),
                roles_read=roles,
            )
        except tuple(errors) as e:
            raise fastapi.HTTPException(
                status_code=409, detail={'error': errors[type(e)]}
            ) from e
        return result

    return await runs.once(
        auth.principal_name, 'step-assign-ticket', idempotency_key, call
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/get-ticket',
    response_model=get_step.Output,
)
async def get_step_ticket(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    _auth: EngineAuth,
) -> dict[str, typing.Any]:
    """Read the ticket of a running get_ticket step. Engine only.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running get_ticket step.
        422: ``ticket_not_found``: the ticket is not a ticket of the
            organization.
        503: ``pull_requests_unavailable``: ClickHouse did not answer.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != get_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running get_ticket step',
        )
    params = get_step.Params.model_validate(step['input'])
    return await ticket_steps.read(db, tasks, org_id, params.ticket)


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/memory-read',
    response_model=read_memory_step.Output,
)
async def read_step_memory(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    _auth: EngineAuth,
) -> dict[str, typing.Any]:
    """Read memory for a running memory_read step. Engine only.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running memory_read step.
        422: ``memory_not_found``: no such file or folder, or the search
            found nothing.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != read_memory_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running memory_read step',
        )
    params = read_memory_step.Params.model_validate(step['input'])
    return await memory_steps.read(db, org_id, params)


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/memory-edit',
    response_model=edit_memory_step.Output,
)
async def edit_step_memory(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Edit memory for a running memory_edit step. Engine only.

    A repeat with the same ``Idempotency-Key`` returns the first result
    and changes nothing.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running memory_edit step, or a call with
            this key did not finish (``outcome_unknown``).
        422: ``memory_refused``: the edit is not valid.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != edit_memory_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running memory_edit step',
        )
    params = edit_memory_step.Params.model_validate(step['input'])
    run = await _run(runs, await _workflow(store, org_id, slug), run_id)
    # A person writes the text only when it is literal in the workflow.
    raw = await _pinned_params(store, org_id, slug, run, step)
    literal = run['origin_kind'] == 'human' and not any(
        _is_template(str(raw.get(field) or ''))
        for field in ('file_text', 'new_str', 'insert_text')
    )

    async def call() -> dict[str, typing.Any]:
        return await memory_steps.edit(
            db, org_id, slug, run, params, literal=literal
        )

    return await runs.once(
        auth.principal_name, 'step-memory-edit', idempotency_key, call
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/update-ticket',
    response_model=update_step.Output,
)
async def update_step_ticket(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Change the ticket of a running update_ticket step. Engine only.

    The changes go through the ticket writes that people use, with the
    workflow service account as the actor (see
    :func:`ticket_steps.update`). A repeat with the same
    ``Idempotency-Key`` returns the first result and changes nothing.
    A refusal after an earlier write of the step is that result, with
    its code in ``error``.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a running update_ticket step, the ticket
            cannot change now (``ticket_closed``, ``session_open``,
            ``chain_pinned``, ``cancel_pending``, ``agent_ticket``,
            ``triggers_pending``, ``not_closed``), its roles, labels,
            or stage changed (``roles_changed``, ``ticket_changed``),
            the owner cannot make agent tickets
            (``owner_forbidden``), the agent is disabled
            (``agent_disabled``), or a call with this key did not
            finish (``outcome_unknown``).
        422: ``ticket_not_found``, ``assignee_not_member``,
            ``agent_not_found``, ``role_not_member``, ``invalid_labels``,
            ``invalid_roles``, ``invalid_due_date``, or
            ``custom_fields_invalid``.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != update_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running update_ticket step',
        )
    params = update_step.Params.model_validate(step['input'])
    caller = ticket_steps.Caller(
        db,
        tasks,
        org_id,
        org_slug,
        ticket_store.Actor('system', auth.principal_name, 'api'),
    )

    async def call() -> dict[str, typing.Any]:
        return await ticket_steps.update(
            caller,
            params,
            reason=f'Reopened by workflow {slug}',
            comment_key=ticket_steps.default_comment_key(
                run_id, str(step['node_key'])
            ),
        )

    return await runs.once(
        auth.principal_name, 'step-update-ticket', idempotency_key, call
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/create-ticket',
    response_model=create_step.Output,
)
async def create_step_ticket(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
) -> dict[str, typing.Any]:
    """Make the ticket of a running create_ticket step. Engine only.

    The ticket has the origin of the run, with the run, the step, and
    the workflow in its origin record (``created_by_*``, not
    ``workflow_run_id``): it is not the work of the step, so the run
    and its reconcile do not cancel it, and an agent that finishes it
    hands it to its owner for review. Its key is ``idempotency_key``,
    else ``<run_id>:<node_key>``, so a repeat returns the first ticket.
    The owner is ``owner``, else the person who would own the task of
    an agent step of the run (see :func:`_step_owner`).

    Raises:
        403: ``owner_forbidden``: the person who activated the workflow
            can no longer make tickets.
        404: No such workflow, run, or step.
        409: The step is not a running create_ticket step,
            ``task_key_conflict``, ``owner_forbidden`` (the owner of an
            agent ticket cannot make agent tickets),
            ``agent_disabled``, or ``initiative_closed``.
        422: ``owner_not_member``, ``assignee_not_member``,
            ``agent_not_found``, ``invalid_due_date``, ``invalid_params``,
            ``role_not_member``, ``project_not_found``,
            ``initiative_not_found``, or ``custom_fields_invalid``.

    """
    step = await _running_step(store, runs, org_id, slug, run_id, node_id)
    if step['node_type'] != create_step.STEP.type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a running create_ticket step',
        )
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    params = create_step.Params.model_validate(step['input'])
    node_key = str(step['node_key'])
    origin = tickets.TaskOrigin(
        run['origin_kind'],
        run['origin_id'],
        {
            **run['origin'],
            'kind': run['origin_kind'],
            ticket_rows.CREATED_BY_RUN: str(run_id),
            ticket_rows.CREATED_BY_NODE: node_key,
            ticket_rows.CREATED_BY_WORKFLOW: str(workflow['id']),
        },
    )
    return await ticket_steps.create(
        ticket_steps.Caller(
            db,
            tasks,
            org_id,
            org_slug,
            ticket_store.Actor('system', auth.principal_name, 'api'),
        ),
        params,
        ticket_steps.NewTicket(
            origin,
            params.idempotency_key or f'{run_id}:{node_key}',
            await _step_owner(
                db,
                org_slug,
                run,
                step,
                await _ticket_owner(tasks, org_id, run),
                None if params.owner else params.agent_id,
            ),
            str(workflow['id']),
        ),
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/failure-notice', response_model=EmailResult
)
async def send_failure_notice(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    mailer: InjectMailer,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Tell the owner team that a run failed. Engine only.

    The ``notify_owner_team`` failure policy (ADR 0021).

    Raises:
        404: No such workflow or run.
        409: The run did not fail, or its policy is not
            ``notify_owner_team``.

    """
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    _, settings = await _version_graph(store, org_id, slug, run['version'])
    if run['status'] != 'failed' or settings.on_failure != 'notify_owner_team':
        raise fastapi.HTTPException(
            status_code=409, detail='No failure notice for this run'
        )

    # Before ``runs.once``: a content error must not store the key.
    notice = _failure_notice(workflow['name'], slug, run)

    async def call() -> dict[str, typing.Any]:
        to = await _recipients(
            db,
            org_id,
            [email_step.Recipient(kind='team', id=workflow['owner_team_id'])],
        )
        return await _send(mailer, org_id, to, notice)

    return await runs.once(
        auth.principal_name, 'failure-notice', idempotency_key, call
    )


def _failure_notice(
    name: str, slug: str, run: dict[str, typing.Any]
) -> common_email.EmailContent:
    """Return the content of a failure notice.

    The recipients may not hold ``ticket:read``, so the failed step is
    shown as :func:`_failure` shows it without task content. The run
    page shows the rest to those who can read it.
    """
    # ``failed_step`` is ``{}`` when no step failed.
    failure = _failure(run.get('failed_step') or None, task_content=False)
    rows = [('Run', run['id'])]
    if failure:
        rows += [
            (
                'Failed step',
                f'{failure["title"]} ({failure["node_type"]},'
                f' attempt {failure["attempt"]})',
            ),
            ('Agent task', failure['task_id']),
            ('Outcome', failure['outcome']),
        ]
    code = (failure or {}).get('error') or _error_code(run['error'])
    ui_url = api_settings.get_server_config().ui_url
    action: dict[str, str] = {}
    if ui_url:
        action = {
            'action_label': 'View run',
            'action_url': f'{ui_url}/agents/workflows/{slug}/runs/{run["id"]}',
        }
    return common_email.EmailContent(
        subject=f'Workflow {name} failed',
        label='Workflow alert',
        status='failure',
        body='Imbi stopped this run. Open the run to see the full log.',
        fields=[
            # A step title has no length limit; a field value has.
            common_email.EmailField(key=key, value=str(value)[:2000])
            for key, value in rows
            if value
        ],
        callout=code or 'See the run for details.',
        callout_label='Error',
        reason='You got this email because your team owns this workflow.',
        **action,
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/ticket-failure-notice',
    response_model=TicketFailureNoticeResult,
)
async def send_ticket_failure_notice(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
    idempotency_key: IdempotencyKey,
) -> dict[str, typing.Any]:
    """Comment on the ticket that started a run that failed or timed
    out. Engine only.

    The ``notify_ticket_on_failure`` setting (ADR 0021, Amendment: tell
    the origin ticket). The comment goes through the same ticket write
    as the comment of an ``update_ticket`` step, by the workflow service
    account, so it starts no ``ticket_commented`` run. Its comment key
    is per run, so a repeat with another ``Idempotency-Key`` does not
    comment twice. A closed ticket gets no comment.

    Raises:
        404: No such workflow, run, or ticket.
        409: The run did not fail or time out, the setting is off in
            the version of the run, or no ticket started the run.

    """
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    _, settings = await _version_graph(store, org_id, slug, run['version'])
    origin: dict[str, typing.Any] = run['origin'] or {}
    short_id = origin.get('task_id')
    if (
        run['status'] not in ('failed', 'timed_out')
        or not settings.notify_ticket_on_failure
        or run['origin_kind'] not in ticket_trigger.KINDS
        or not isinstance(short_id, str)
    ):
        raise fastapi.HTTPException(
            status_code=409, detail='No ticket failure notice for this run'
        )
    body = _ticket_failure_notice(workflow['name'], slug, run)
    actor = ticket_store.Actor('system', auth.principal_name, 'api')

    async def call() -> dict[str, typing.Any]:
        try:
            await tasks.reply(
                org_id,
                short_id,
                body,
                actor,
                comment_key=f'{run_id}/failure-notice',
            )
        except ticket_store.TaskClosed:
            return {'ticket': short_id, 'commented': False}
        except ticket_store.TaskNotFound as e:
            raise fastapi.HTTPException(
                status_code=404, detail=f'Ticket {short_id} not found'
            ) from e
        return {'ticket': short_id, 'commented': True}

    return await runs.once(
        auth.principal_name, 'ticket-failure-notice', idempotency_key, call
    )


def _ticket_failure_notice(
    name: str, slug: str, run: dict[str, typing.Any]
) -> str:
    """Return the comment of a ticket failure notice: what stopped
    the run, and that the owner must act. Only the error code of the
    failed step is shown, as in :func:`_failure_notice`."""
    if run['status'] == 'timed_out':
        what = f'Workflow {name} stopped: the run passed its max run time.'
    else:
        failure = _failure(run.get('failed_step') or None, task_content=False)
        code = (failure or {}).get('error') or _error_code(run['error'])
        what = f'Workflow {name} failed'
        if failure:
            what += f' at step {failure["title"] or failure["node_key"]}'
        what += f' ({code}).' if code else '.'
    text = (
        f'{what} The run will not do anything more for this ticket,'
        ' so retry the run or take the next step on the ticket yourself.'
    )
    ui_url = api_settings.get_server_config().ui_url
    if ui_url:
        text += f'\n\nRun: {ui_url}/agents/workflows/{slug}/runs/{run["id"]}'
    return text


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/agent-task',
    response_model=StepAgentTask,
)
async def step_agent_task(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
) -> dict[str, typing.Any]:
    """Make the task of a running agent step, or return it. Engine only.

    A repeat, after a crash or for a retry of the step, returns the
    first task: the key is the same. An operator retry of the step
    (:func:`retry_agent_step`) changes the key, so the step makes a new
    task. The owner of the task (see
    :func:`_step_owner`) must still be able to make agent tasks in the
    org. The engine polls this route until the task is closed.

    The agent comes from the pinned version, and the project and the
    parent ticket from the pinned version or the step input (see
    :func:`_pinned_agent_ids`). A task with the key that this step did
    not make, or that has another agent, is refused. A task that this
    step made and that its agent handed off to a person is still the
    step's task: it is pending until the person closes it.

    With ``parent_ticket``, the task is a child of that ticket of the
    org (``parent_id``), and keeps the origin of the run, so the run
    still gets its outcome. The activator must be able to read tickets
    when the task is made; a repeat that returns the task does not
    check the parent again. A closed parent, or one with a cancel,
    still takes the child: the parent is a relation only, and the run,
    not the parent, owns the task. A parent in an initiative that is
    done or cancelled takes no child (``409``, ``initiative_closed``).

    Raises:
        403: ``owner_forbidden``: the owner cannot make agent tasks.
            ``parent_ticket_forbidden``: the activator cannot read
            tickets.
        404: No such workflow, run, or step.
        409: The step is not a running agent step, the agent is
            disabled, or ``task_key_conflict``.
        422: ``agent_not_found``, ``agent_params_not_literal``,
            ``trigger_project_missing``, ``project_not_rendered``,
            ``parent_ticket_not_rendered``, ``parent_ticket_not_found``,
            the project or the budget is not valid, or
            ``custom_fields_invalid`` (see :func:`tickets.make_task`).

    """
    workflow = await _workflow(store, org_id, slug)
    run, step, origin, key = await _agent_step(runs, workflow, run_id, node_id)
    agent_id, project_id, parent = await _pinned_agent_ids(
        store, org_id, slug, run, step
    )
    task = await tasks.find_by_idempotency_key(
        org_id, origin.kind, origin.id, key
    )
    if task is None:
        if step['status'] != 'running':
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'Step {node_id!r} is not a running agent step',
            )
        owner = await _step_owner(
            db,
            org_slug,
            run,
            step,
            await _ticket_owner(tasks, org_id, run),
            agent_id,
        )
        if owner is None:
            raise fastapi.HTTPException(
                status_code=403, detail={'error': 'owner_forbidden'}
            )
        if parent is not None and not await tickets.may_read(
            db, org_slug, run['activated_by']
        ):
            raise fastapi.HTTPException(
                status_code=403, detail={'error': 'parent_ticket_forbidden'}
            )
        records = await db.execute(
            _AGENT_SLUG_QUERY, {'id': agent_id, 'org': org_id}, ['slug']
        )
        if not records:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'agent_not_found'}
            )
        try:
            params = agent_step.Params.model_validate(step['input'] or {})
            data = tickets.AgentTaskCreate(
                agent_slug=str(graph.parse_agtype(records[0]['slug'])),
                title=params.task_title
                or f'{workflow["name"]}: {step["title"]}',
                description=await _task_description(
                    tasks, org_id, origin, run_id, step, params.instruction
                ),
                project_ids=[project_id] if project_id else [],
                budget=params.budget,
                custom_fields=params.custom_fields,
            )
        except pydantic.ValidationError as e:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'invalid_params'}
            ) from e
        try:
            task, _ = await tickets.make_task(
                db,
                tasks,
                org_slug,
                org_id,
                data,
                origin,
                key,
                owner,
                ticket_store.Actor('system', auth.principal_name, 'api'),
                agent_step.output_schema(params.output_fields),
                parent,
            )
        except ticket_store.ParentNotFound as e:
            raise fastapi.HTTPException(
                status_code=422, detail={'error': 'parent_ticket_not_found'}
            ) from e
    # A hand-off to a person clears agent_id: the step keeps the task.
    if not _made_by_step(task, run_id, step['node_key']) or (
        task['assignee_kind'] == 'agent' and task['agent_id'] != agent_id
    ):
        raise _task_key_conflict()
    if task['status'] != 'closed':
        return _step_agent_task(task)
    turn, attributes = await asyncio.gather(
        tasks.last_agent_turn(task), workflow_tickets.attributes(db, task)
    )
    # Never the thinking of the agent: last_agent_turn reads text turns.
    summary = turn if turn is not None else task['outcome_reason'] or ''
    return {**_step_agent_task(task, summary), **attributes}


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/agent-task/cancel',
    status_code=204,
)
async def cancel_step_agent_task(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    store: workflows.Store,
    runs: workflows.Runs,
    tasks: ticket_store.Store,
    auth: EngineAuth,
) -> None:
    """Cancel the task of an agent step and its open descendants.
    Engine only.

    The engine calls this when it closes a run whose agent step is
    running. The child tickets that the task made run in their own
    sessions, so they are cancelled too, or they go on (and open pull
    requests) after the run is cancelled. A step with no task, or with
    a closed task, is not an error; the open descendants of a closed
    task are still cancelled. A descendant that another run's agent
    step made (``parent_ticket``), and its subtree, is skipped: that
    run owns it (see :meth:`tickets.TicketStore.cancel_tree`).

    Raises:
        404: No such workflow, run, or step.
        409: The step is not an agent step.

    """
    workflow = await _workflow(store, org_id, slug)
    _, step, origin, key = await _agent_step(runs, workflow, run_id, node_id)
    task = await tasks.find_by_idempotency_key(
        org_id, origin.kind, origin.id, key
    )
    # A task that the step did not make is never cancelled here.
    if task is None or not _made_by_step(task, run_id, step['node_key']):
        return
    await tasks.cancel_tree(
        task, ticket_store.Actor('system', auth.principal_name, 'api')
    )


#: The status of each error of the run workflow route.
_CHILD_REFUSALS: dict[str, int] = {
    'workflow_not_found': 404,
    'workflow_not_active': 409,
    manual.NoManualTrigger.code: 422,
    manual.InvalidInputs.code: 422,
    manual.Forbidden.code: 403,
    manual.PrincipalUnavailable.code: 409,
    'lineage_limit_reached': 409,
    'step_not_running': 409,
    'swarm_not_found': 404,
    'swarm_not_active': 409,
}


def _child_refused(code: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=_CHILD_REFUSALS[code],
        detail={'error': code, 'retry': False, 'message': message},
    )


async def _typed_step(
    runs: workflows.RunStore,
    workflow: workflows.Row,
    run_id: uuid.UUID,
    node_id: str,
    node_type: str,
) -> tuple[workflows.Row, workflows.Row, str]:
    """Return the run, its ``node_type`` step, and the idempotency key
    of the work that the step starts, ``<run_id>:<node_key>``, and
    ``<run_id>:<node_key>:r<n>`` after operator retry ``n`` reopened
    the step (:func:`_task_key`).

    Raises:
        404: No such run or step.
        409: The step is not a ``node_type`` step.

    """
    run = await _run(runs, workflow, run_id)
    step = next(
        (s for s in await runs.steps(run_id) if s['node_id'] == node_id),
        None,
    )
    if step is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} has no step {node_id!r}'
        )
    if step['node_type'] != node_type:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Step {node_id!r} is not a {node_type} step',
        )
    return run, step, _task_key(run_id, step['node_key'], step['task_attempt'])


def _child_origin(
    workflow: workflows.Row, run: workflows.Row, node_id: str
) -> dict[str, typing.Any]:
    """Return the origin record of the child run of a step of ``run``.

    The depth is one more than the parent's, where a parent that
    records no depth is depth 1, and the lineage is the parent's, else
    the parent run. The person of the
    parent's origin owns the tickets of the child run too.
    """
    parent: dict[str, typing.Any] = run['origin'] or {}
    origin: dict[str, typing.Any] = {
        'kind': workflows.runs.CHILD_KIND,
        'parent_run_id': str(run['id']),
        'parent_workflow': workflow['slug'],
        'parent_node_id': node_id,
        'depth': int(parent.get('depth', 1)) + 1,
        'lineage': str(parent.get('lineage') or run['id']),
    }
    if parent.get('user'):
        origin['user'] = parent['user']
    return origin


def _run_principals(run: workflows.Row) -> set[str]:
    """Return the people a child step of ``run`` acts for: the
    activator, and the person of the run's origin when it has one. A
    person cannot start through a parent run what they cannot start
    directly."""
    origin: dict[str, typing.Any] = run['origin'] or {}
    return {p for p in (run['activated_by'], origin.get('user')) if p}


async def _checked_principals(
    db: graph.Graph, run: workflows.Row
) -> dict[str, bool]:
    """Return each principal of ``run`` (:func:`_run_principals`) and
    whether it is an admin.

    Raises:
        HTTPException: ``principal_unavailable``: a principal is not
            an Imbi user, or is not active.

    """
    checked: dict[str, bool] = {}
    for principal in _run_principals(run):
        try:
            checked[principal] = await manual.check_principal(db, principal)
        except manual.Refused as error:
            raise _child_refused(error.code, str(error)) from error
    return checked


async def _start_child(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    runs: workflows.RunStore,
    org_id: str,
    workflow: workflows.Row,
    run: workflows.Row,
    step: workflows.Row,
    key: str,
) -> workflows.Row:
    """Start the child run of a ``run_workflow`` step, as the activator
    of the parent run and the person of its origin.

    The engine starts it, not a person, so a child run that repeats the
    target's dedupe key within the window is written ``skipped``, with
    ``duplicate_of``, as a webhook run is.

    Raises:
        HTTPException: An error of :data:`_CHILD_REFUSALS`.

    """
    step_input: dict[str, typing.Any] = step['input'] or {}
    slug = str(step_input.get('workflow') or '')
    target = await store.get(org_id, slug) if slug else None
    if target is None:
        raise _child_refused('workflow_not_found', f'No workflow {slug!r}')
    if target['status'] != 'active' or target['active_version'] is None:
        raise _child_refused(
            'workflow_not_active', f'Workflow {slug!r} is not active'
        )
    wf_graph, settings = await _version_graph(
        store, org_id, slug, target['active_version']
    )
    try:
        trigger = manual.manual_trigger(wf_graph, step_input.get('trigger'))
        if trigger.params.get('who') != 'anyone':
            for principal, admin in (
                await _checked_principals(db, run)
            ).items():
                await manual.check_who(
                    db, trigger, target['owner_team_id'], principal, admin
                )
        payload: dict[str, typing.Any] = manual.check_inputs(
            trigger, step_input.get('inputs') or {}, convert=True
        )
    except manual.Refused as error:
        raise _child_refused(error.code, str(error)) from error
    origin = _child_origin(workflow, run, step['node_id'])
    if origin['depth'] > ticket_trigger.MAX_DEPTH:
        raise _lineage_limit_reached()
    try:
        concurrency_key = validation.concurrency_key(
            settings, str(target['id']), payload
        )
    except ValueError as error:
        raise _child_refused(
            manual.InvalidInputs.code,
            'The input that the concurrency key uses is empty',
        ) from error
    try:
        child, _ = await runs.start_child(
            workflows.NewRun(
                organization_id=org_id,
                workflow_id=target['id'],
                version=target['active_version'],
                trigger_node_id=trigger.id,
                origin_kind=workflows.runs.CHILD_KIND,
                origin_id=str(run['id']),
                origin=origin,
                idempotency_key=key,
                payload=payload,
                concurrency_key=concurrency_key,
                activated_by=target['activated_by'],
                dedupe_key=validation.dedupe_key(settings, payload),
                dedupe_window_seconds=settings.dedupe_window_seconds,
                skip_duplicate=True,
            ),
            ticket_trigger.MAX_LINEAGE_RUNS,
        )
    except workflows.runs.LineageLimitReached as error:
        raise _lineage_limit_reached() from error
    except workflows.NotActive as error:
        raise _child_refused(
            'workflow_not_active', f'Workflow {slug!r} is not active'
        ) from error
    return child


def _lineage_limit_reached() -> fastapi.HTTPException:
    return _child_refused(
        'lineage_limit_reached',
        f'A lineage is at most {ticket_trigger.MAX_DEPTH} runs deep '
        f'and starts at most {ticket_trigger.MAX_LINEAGE_RUNS} runs '
        'an hour',
    )


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/run-workflow',
    response_model=StepChildRun,
)
async def step_run_workflow(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    _: EngineAuth,
) -> dict[str, typing.Any]:
    """Start the child run of a running ``run_workflow`` step, or return
    it. Engine only.

    The target, its trigger, and the inputs come from the rendered
    input of the step. The child run has the idempotency key
    ``<run_id>:<node_key>``, or ``<run_id>:<node_key>:r<n>`` after
    operator retry ``n`` reopened the step; a repeat returns that run
    with no other check, even when the target or the lineage changed
    since. The lookup waits for a request with the same key that is
    writing its child run, and a refused start looks again, so a repeat
    that overlaps that write gets its run, never a refusal.

    The target's ``who`` is checked against the activator of the
    parent run, and against the person of the parent's origin
    (``origin['user']``) when it has one. When ``who`` is ``anyone``,
    Imbi does not check these principals, so ``principal_unavailable``
    does not apply. A string that a template
    rendered for a ``number`` or ``boolean`` input is converted when it
    parses as one.

    A refused child run has ``detail.error`` and ``detail.retry``
    (``False``).

    Raises:
        403: ``forbidden``: the activator or the person of the origin
            is an active user that does not pass ``who``.
        404: No such workflow, run, or step; ``workflow_not_found``.
        409: The step is not a ``run_workflow`` step;
            ``step_not_running``, ``workflow_not_active``,
            ``lineage_limit_reached``; ``principal_unavailable``: the
            target's ``who`` is not ``anyone``, and the activator or
            the person of the origin is not an Imbi user, or is not
            active.
        422: ``no_manual_trigger``, ``invalid_inputs``.

    """
    workflow = await _workflow(store, org_id, slug)
    run, step, key = await _typed_step(
        runs, workflow, run_id, node_id, run_workflow_step.STEP.type
    )
    child = await runs.child_run(org_id, run_id, key)
    if child is None:
        if step['status'] != 'running':
            raise _child_refused(
                'step_not_running', f'Step {node_id!r} is not running'
            )
        try:
            child = await _start_child(
                db, store, runs, org_id, workflow, run, step, key
            )
        except fastapi.HTTPException:
            child = await runs.child_run(org_id, run_id, key)
            if child is None:
                raise
    step_input: dict[str, typing.Any] = step['input'] or {}
    return {
        'workflow': str(step_input.get('workflow') or ''),
        'run_id': child['id'],
        'status': child['status'],
    }


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/run-workflow/cancel',
    status_code=204,
)
async def cancel_step_run_workflow(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    store: workflows.Store,
    runs: workflows.Runs,
    _: EngineAuth,
) -> None:
    """Ask the engine to stop the child run of a ``run_workflow`` step.
    Engine only.

    A step with no child run, or with a closed one, is not an error. A
    cancel that overlaps a request writing the child run waits for it
    and cancels that run.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a ``run_workflow`` step.

    """
    workflow = await _workflow(store, org_id, slug)
    _run_row, _step_row, key = await _typed_step(
        runs, workflow, run_id, node_id, run_workflow_step.STEP.type
    )
    await runs.cancel_child(org_id, run_id, key)


class StepSwarmRun(pydantic.BaseModel):
    """The swarm run of a ``run_swarm`` step."""

    swarm: str
    run_id: uuid.UUID
    state: str
    #: The number of projects in each project run state.
    counts: dict[str, int]


#: The namespace of the id of the swarm run of a ``run_swarm`` step: the
#: id is a hash of the step's key, so a repeat finds the run, and two
#: requests at the same time cannot both insert it.
_SWARM_RUN_NAMESPACE = uuid.UUID('6f1d7c55-35f4-4f43-9f61-2a5e3d0f9b7e')


def _swarm_run_id(org_id: str, key: str) -> uuid.UUID:
    return uuid.uuid5(_SWARM_RUN_NAMESPACE, f'{org_id}:{key}')


async def _swarm_start(
    store: workflows.WorkflowStore,
    org_id: str,
    slug: str,
    run: workflows.Row,
    step: workflows.Row,
) -> tuple[str, swarms_api.SwarmRunStart]:
    """Return the swarm slug and the start of the swarm run of a
    ``run_swarm`` step, from its rendered input.

    A pinned :data:`run_swarm_step.TRIGGER_PROJECT` in ``project_ids``
    is the project in the run's origin.

    Raises:
        HTTPException: ``trigger_project_missing``, ``invalid_inputs``.

    """
    pinned: list[typing.Any] = (
        await _pinned_params(store, org_id, slug, run, step)
    ).get('project_ids') or []
    rendered: dict[str, typing.Any] = dict(step['input'] or {})
    # Only the field that the target names counts.
    if (
        rendered.get('target', 'project_ids') == 'project_ids'
        and run_swarm_step.TRIGGER_PROJECT in pinned
    ):
        project = _trigger_project(run)
        items: list[typing.Any] = rendered.get('project_ids') or []
        rendered['project_ids'] = [
            project if value == run_swarm_step.TRIGGER_PROJECT else item
            for value, item in zip(pinned, items, strict=False)
        ]
    try:
        params = run_swarm_step.Params.model_validate(rendered)
        # Only the field that the target names counts.
        target = {
            params.target: params.target == 'all_projects'
            or getattr(params, params.target)
        }
        options = params.model_dump(
            include=set(swarms_api.SwarmRunOptions.model_fields)
        )
        return params.swarm, swarms_api.SwarmRunStart.model_validate(
            {'target': target, 'options': options}
        )
    except pydantic.ValidationError as error:
        raise _child_refused(
            manual.InvalidInputs.code, str(error.errors()[0]['msg'])
        ) from error


async def can_run_swarms(db: graph.Graph, org_slug: str, email: str) -> bool:
    """Return whether ``email`` can start a swarm run in the org: an
    admin, or a member with ``swarm:run`` and ``project:read``."""
    if await manual.is_admin(db, email):
        return True
    held = await common_permissions.load_principal_permissions(
        db, 'User', 'email', email, org_slug=org_slug
    )
    return all(
        common_permissions.holds(p, held)
        for p in run_swarm_step.required_permissions({})
    )


async def _start_swarm_run(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    swarm_store: swarms.SwarmStore,
    runners: harness.HarnessStore,
    tasks: ticket_store.TicketStore,
    org_id: str,
    org_slug: str,
    workflow: workflows.Row,
    run: workflows.Row,
    step: workflows.Row,
    key: str,
) -> workflows.Row:
    """Start the swarm run of a ``run_swarm`` step, as the activator of
    the workflow run. The project runs act for the activator of the
    active version of the swarm, as for a run that a person starts.

    Raises:
        HTTPException: An error of :data:`_CHILD_REFUSALS`, or of
            :func:`swarms_api.check_valid` or :func:`swarms_api.start_run`.

    """
    slug, data = await _swarm_start(store, org_id, workflow['slug'], run, step)
    swarm = await swarm_store.get(org_id, slug)
    if swarm is None:
        raise _child_refused('swarm_not_found', f'No swarm {slug!r}')
    version = (
        await swarm_store.version(org_id, swarm['id'], swarm['active_version'])
        if swarm['active_version'] is not None
        else None
    )
    if version is None or version['state'] != 'active':
        raise _child_refused(
            'swarm_not_active', f'Swarm {slug!r} has no active version'
        )
    for principal in await _checked_principals(db, run):
        if not await can_run_swarms(db, org_slug, principal):
            raise _child_refused(
                manual.Forbidden.code,
                f'{principal} cannot run swarms in the organization',
            )
    swarms_api.check_valid(version['definition'])
    # The key lets the sweeper find a swarm run of an earlier attempt.
    origin: dict[str, typing.Any] = {
        **_child_origin(workflow, run, step['node_id']),
        'key': key,
    }
    if origin['depth'] > ticket_trigger.MAX_DEPTH:
        raise _lineage_limit_reached()

    async def check_lineage(conn: psycopg.AsyncConnection[typing.Any]) -> None:
        # In the transaction of the insert, so that two writers of the
        # lineage cannot both pass the count.
        await workflows.runs.check_lineage(
            conn, org_id, origin['lineage'], ticket_trigger.MAX_LINEAGE_RUNS
        )

    try:
        return await swarms_api.start_run(
            db,
            swarm_store,
            tasks,
            org_slug,
            swarm,
            version,
            data,
            await swarms_api.pinned_plugins(
                runners, org_id, version['definition']
            ),
            started_by=run['activated_by'],
            run_id=_swarm_run_id(org_id, key),
            origin=origin,
            before_insert=check_lineage,
        )
    except workflows.runs.LineageLimitReached as error:
        raise _lineage_limit_reached() from error


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/swarm-run',
    response_model=StepSwarmRun,
)
async def step_swarm_run(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    swarm_store: swarms.Store,
    runners: harness.Store,
    tasks: ticket_store.Store,
    _: EngineAuth,
) -> dict[str, typing.Any]:
    """Start the swarm run of a running ``run_swarm`` step, or return
    it with its counts. Engine only.

    The swarm, the target, and the options come from the rendered input
    of the step. The swarm run id is a hash of the key of the step,
    ``<run_id>:<node_key>``, or ``<run_id>:<node_key>:r<n>`` after
    operator retry ``n``: a repeat returns that run with no other check.

    The activator of the workflow run, and the person of its origin
    when it has one, must hold ``swarm:run`` and ``project:read``, as at
    activation. The swarm run counts as one
    level of the depth of the run's lineage, and its tickets carry it.

    A refused run has ``detail.error``, and ``detail.retry`` (``False``)
    for the errors of the step.

    Raises:
        403: ``forbidden``: the activator or the person of the origin
            is an active user that cannot run swarms.
        404: No such workflow, run, or step; ``swarm_not_found``.
        409: The step is not a ``run_swarm`` step; ``step_not_running``,
            ``swarm_not_active``, ``lineage_limit_reached``, or an error
            of the start of a swarm run; ``principal_unavailable``: the
            activator or the person of the origin is not an Imbi user,
            or is not active.
        422: ``invalid_inputs``, ``trigger_project_missing``, or an
            error of the start of a swarm run.

    """
    workflow = await _workflow(store, org_id, slug)
    run, step, key = await _typed_step(
        runs, workflow, run_id, node_id, run_swarm_step.STEP.type
    )
    swarm_run_id = _swarm_run_id(org_id, key)
    found = await swarm_store.run(org_id, swarm_run_id)
    if found is None:
        if step['status'] != 'running':
            raise _child_refused(
                'step_not_running', f'Step {node_id!r} is not running'
            )
        try:
            found = await _start_swarm_run(
                db,
                store,
                swarm_store,
                runners,
                tasks,
                org_id,
                org_slug,
                workflow,
                run,
                step,
                key,
            )
        except (psycopg.errors.UniqueViolation, fastapi.HTTPException):
            # A request at the same time can insert the run before this
            # request inserts it or refuses to start it.
            found = await swarm_store.run(org_id, swarm_run_id)
            if found is None:
                raise
    state, counts = await swarm_store.progress(swarm_run_id)
    step_input: dict[str, typing.Any] = step['input'] or {}
    return {
        'swarm': str(step_input.get('swarm') or ''),
        'run_id': swarm_run_id,
        'state': state,
        'counts': counts,
    }


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/swarm-run/cancel',
    status_code=204,
)
async def cancel_step_swarm_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    store: workflows.Store,
    runs: workflows.Runs,
    swarm_store: swarms.Store,
    tasks: ticket_store.Store,
    _: EngineAuth,
) -> None:
    """Cancel the swarm run of a ``run_swarm`` step. Engine only.

    A step with no swarm run, or with an ended one, is not an error.

    Raises:
        404: No such workflow, run, or step.
        409: The step is not a ``run_swarm`` step.

    """
    workflow = await _workflow(store, org_id, slug)
    _run_row, _step_row, key = await _typed_step(
        runs, workflow, run_id, node_id, run_swarm_step.STEP.type
    )
    found = await swarm_store.run(org_id, _swarm_run_id(org_id, key))
    if found is not None:
        await swarm_service.cancel(swarm_store, tasks, found)


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/retry', status_code=204
)
async def retry_agent_step(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    auth: RecoverAuth,
    data: StepRetry | None = None,
) -> None:
    """Run the failed agent step of a failed run again, with a new task
    (ADR 0021, retry a failed agent step).

    The run opens again and goes on from the step. The steps that the
    failure cancelled are pending again, and the max run time counts
    again from now. The description of the new task adds what happened
    to the task before it, and ``note``.

    A note is an instruction to the agent, so the caller who sends one
    owns the new task (see :func:`_step_owner`), and must be a person
    who can make agent tasks. Without a note, the step owner owns it.

    Raises:
        403: A note from a caller who is not a person, or who cannot
            make agent tasks in the org.
        404: No such workflow or run.
        409: The run is not failed, is archived, has a cancel request,
            or has a running run of its concurrency key; or the step is
            not the agent step that failed the run.

    """
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    wf_graph, _ = await _version_graph(store, org_id, slug, run['version'])
    if all(n.id != node_id for n in wf_graph.nodes):
        # The step of one item of a for_each step: its item failed, not
        # the run.
        raise fastapi.HTTPException(
            status_code=409, detail=f'Step {node_id!r} cannot run again'
        )
    note = data.note if data else None
    by = None
    if note is not None:
        by = auth.require_user.email
        if not await tickets.may_create(db, org_slug, by):
            raise fastapi.HTTPException(
                status_code=403,
                detail='A note needs ticket:create: its author owns the task',
            )
    if not await runs.retry_agent_step(run_id, node_id, note, by):
        raise fastapi.HTTPException(
            status_code=409, detail=f'Step {node_id!r} cannot run again'
        )


class HttpStepCall(pydantic.BaseModel):
    """One call of a running HTTP request step: the request that the
    engine rendered, without its secrets."""

    #: The attempt of the step. It must be the step's current attempt.
    attempt: int = pydantic.Field(ge=1)
    method: http_step.Method
    url: str = pydantic.Field(min_length=1, max_length=8192)
    headers: dict[str, str] = {}
    query: dict[str, str] = {}
    body: pydantic.JsonValue = None
    project_id: str | None = None
    #: Seconds left in the step. The call gets the lesser of this and
    #: :data:`HTTP_CALL_TIMEOUT`.
    time_limit_seconds: float | None = pydantic.Field(default=None, gt=0)


#: Seconds one request of an HTTP request step may take at most.
HTTP_CALL_TIMEOUT = 60.0
#: A ``running`` call older than this did not finish: a repeat of its
#: idempotency key sets it to ``outcome_unknown``. It covers the request
#: and the revocation of the secret's lease and its audit write after.
HTTP_STALE_AFTER = HTTP_CALL_TIMEOUT + 2 * secrets_broker.REVOKE_TIMEOUT + 15
#: The HTTP status and the ``retry`` flag of each error code of the
#: route (``detail={'error': <code>, 'retry': <bool>}``). Any other
#: code, such as a secret broker refusal, is ``422`` and not retried.
HTTP_CALL_ERRORS: dict[str, tuple[int, bool]] = {
    'call_in_progress': (409, True),
    'outcome_unknown': (409, False),
    'run_not_active': (409, False),
    'step_not_running': (409, False),
    'stale_attempt': (409, False),
    'http_timeout': (504, True),
    'http_transport_error': (502, True),
    'response_too_large': (502, False),
    'response_encoded': (502, False),
    'secret_provider_unavailable': (503, True),
}


#: The text of an error code, when the code alone does not say what
#: to change.
_HTTP_ERROR_MESSAGES = {
    'address_not_allowed': 'The host resolves to an address that is not '
    'public. An operator can allow private addresses with '
    'IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES=true on imbi-api.',
}


def _http_error(code: str) -> fastapi.HTTPException:
    status, retry = HTTP_CALL_ERRORS.get(code, (422, False))
    detail: dict[str, typing.Any] = {'error': code, 'retry': retry}
    if code in _HTTP_ERROR_MESSAGES:
        detail['message'] = _HTTP_ERROR_MESSAGES[code]
    return fastapi.HTTPException(status_code=status, detail=detail)


def _http_repeat(row: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """The answer to a repeat of an idempotency key."""
    match row['status']:
        case 'done':
            return typing.cast(dict[str, typing.Any], row['result'])
        case 'running':
            raise _http_error('call_in_progress')
        case 'failed':
            raise _http_error(str(row['error']))
        case _:
            raise _http_error('outcome_unknown')


async def _http_project(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    run: workflows.Row,
    pinned: http_step.Params,
    rendered: str | None,
) -> tuple[str, ...]:
    """Return the project of the step: none when the pinned version
    has none, the run's origin project for a pinned
    :data:`agent_step.TRIGGER_PROJECT`, else the rendered one.

    Raises:
        422: ``project_not_found``: the project is not in the org.
            ``trigger_project_missing``: the run's origin has no
            project.

    """
    if pinned.project_id is None:
        return ()
    try:
        project = (
            _trigger_project(run)
            if pinned.project_id == agent_step.TRIGGER_PROJECT
            else (rendered or '').strip()
        )
    except fastapi.HTTPException:
        raise _http_error('trigger_project_missing') from None
    if not project:
        return ()
    try:
        await organizations.member_project_org_id(
            org_slug, project, db, org_id
        )
    except fastapi.HTTPException:
        raise _http_error('project_not_found') from None
    return (project,)


@workflow_runs_router.post(
    '/{slug}/runs/{run_id}/steps/{node_id}/http',
    response_model=http_step.Output,
    response_model_exclude={'result'},
)
async def run_step_http(
    org_slug: str,
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    node_id: str,
    data: HttpStepCall,
    db: graph.Pool,
    store: workflows.Store,
    runs: workflows.Runs,
    calls: workflows.PluginCalls,
    broker: secret_broker.Broker,
    auth: EngineAuth,
    idempotency_key: typing.Annotated[
        str,
        fastapi.Header(alias='Idempotency-Key', min_length=1, max_length=256),
    ],
) -> dict[str, typing.Any]:
    """Send the request of a running HTTP request step. Engine only.

    The step's ``secrets`` and ``auth`` come from the run's pinned
    version. The ``Idempotency-Key`` is ``<run_id>:<node_key>:<attempt>``,
    with the current attempt or an earlier one: a repeat of the key gets
    the first response and sends nothing. An
    error has ``detail={'error': <code>, 'retry': <bool>}`` (see
    :data:`HTTP_CALL_ERRORS`).

    Raises:
        404: No such workflow, run, or step.
        409: The run is not running (``run_not_active``), the step is
            not a running HTTP request step (``step_not_running``),
            ``attempt`` is not its current attempt (``stale_attempt``),
            a call with the key still runs (``call_in_progress``), or
            one did not finish (``outcome_unknown``).
        422: The request is not valid (such as ``header_not_allowed``
            or ``invalid_idempotency_key``), the project is not in the
            org, the secret is refused (a secret broker error code), or
            the address is not public (``address_not_allowed``).
        502: No whole response (``http_transport_error``,
            ``response_too_large``, ``response_encoded``).
        503: The secret provider is not available.
        504: No response in time (``http_timeout``).

    """
    deadline = asyncio.get_running_loop().time() + min(
        HTTP_CALL_TIMEOUT, data.time_limit_seconds or HTTP_CALL_TIMEOUT
    )
    workflow = await _workflow(store, org_id, slug)
    run = await _run(runs, workflow, run_id)
    if run['status'] != 'running':
        raise _http_error('run_not_active')
    step = next(
        (s for s in await runs.steps(run_id) if s['node_id'] == node_id),
        None,
    )
    if step is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} has no step {node_id!r}'
        )
    if step['node_type'] != http_step.STEP.type or step['status'] != 'running':
        raise _http_error('step_not_running')
    if step['attempt'] != data.attempt:
        raise _http_error('stale_attempt')
    prefix = f'{run_id}:{step["node_key"]}:'
    key_attempt = idempotency_key.removeprefix(prefix)
    if (
        not idempotency_key.startswith(prefix)
        or not re.fullmatch(r'[1-9][0-9]{0,8}', key_attempt)
        or int(key_attempt) > data.attempt
    ):
        raise _http_error('invalid_idempotency_key')
    try:
        pinned = http_step.Params.model_validate(
            await _pinned_params(store, org_id, slug, run, step)
        )
    except pydantic.ValidationError:
        raise _http_error('invalid_params') from None
    secret = pinned.secrets[pinned.auth] if pinned.auth else None
    try:
        url = http_calls.target(data.url, secret=secret is not None)
        http_calls.check_headers(
            data.headers, None if secret is None else secret.header
        )
    except http_calls.CallError as error:
        raise _http_error(error.code) from None
    projects = await _http_project(
        db, org_slug, org_id, run, pinned, data.project_id
    )
    row, new = await calls.start(
        {
            'organization_id': org_id,
            'principal': auth.principal_name,
            'idempotency_key': idempotency_key,
            'run_id': str(run_id),
            'integration_slug': '',
            'step_type': http_step.STEP.type,
        },
        HTTP_STALE_AFTER,
    )
    if not new:
        if (
            str(row['run_id']) != str(run_id)
            or row['step_type'] != http_step.STEP.type
        ):
            raise _http_error('invalid_idempotency_key')
        return _http_repeat(row)
    try:
        output = await _send_http(
            broker,
            secrets_broker.WorkflowContext(
                organization_id=org_id,
                workflow_id=str(workflow['id']),
                run_id=run_id,
                node_key=step['node_key'],
                project_ids=projects,
            ),
            http_calls.Request(
                data.method, data.url, data.headers, data.query, data.body
            ),
            url,
            secret,
            deadline,
        )
    except (http_calls.CallError, secret_providers.BrokerError) as error:
        await calls.finish(row['id'], error=error.code)
        raise _http_error(error.code) from None
    except Exception as error:  # noqa: BLE001 - translated below
        # The type only: the frame holds the secret.
        LOGGER.error(
            'HTTP request step %s failed: %s', node_id, type(error).__name__
        )
        await calls.finish(row['id'], error='http_transport_error')
        raise _http_error('http_transport_error') from None
    await calls.finish(row['id'], result=output)
    return output


async def _send_http(
    broker: secrets_broker.Broker,
    context: secrets_broker.WorkflowContext,
    request: http_calls.Request,
    url: httpx.URL,
    secret: http_step.Secret | None,
    deadline: float,
) -> dict[str, typing.Any]:
    """Send ``request``, with ``secret`` when the step has one, by
    ``deadline`` on the event loop's clock: the time to resolve the
    secret counts, and the request also ends with the secret's TTL. The
    revocation of the secret's lease comes after, and has its own
    limit."""
    allow_private = api_settings.get_workflow_http().allow_private_addresses
    loop = asyncio.get_running_loop()
    budget = deadline - loop.time()
    if budget <= 0:
        raise http_calls.CallError('http_timeout', retry=True)
    if secret is None:
        return await http_calls.send(
            request, url, timeout=budget, allow_private=allow_private
        )
    async with contextlib.AsyncExitStack() as stack:
        try:
            async with asyncio.timeout_at(deadline):
                header_secret = await stack.enter_async_context(
                    broker.workflow_secret(
                        context,
                        secret.reference,
                        secret.purpose,
                        url.host,
                        max(1, math.ceil(budget)),
                    )
                )
                left = min(deadline - loop.time(), header_secret.ttl_seconds)
                if left <= 0:
                    raise TimeoutError
                return await http_calls.send(
                    request,
                    url,
                    timeout=left,
                    allow_private=allow_private,
                    secret=(secret.header, secret.prefix, header_secret.value),
                )
        except TimeoutError:
            raise http_calls.CallError('http_timeout', retry=True) from None


@workflow_runs_router.post('/{slug}/test-runs', response_model=TestRunResult)
async def test_run(
    org_id: OrgId,
    slug: str,
    store: workflows.Store,
    _: RunAuth,
    data: TestRunCreate | None = None,
) -> TestRunResult:
    """Walk a version with the sample output of each step.

    Nothing is called, sent, or written.

    Raises:
        404: No such workflow, version, or trigger.
        422: The version has errors, or a port is out of range.

    """
    data = data or TestRunCreate()
    workflow = await _workflow(store, org_id, slug)
    wf_graph, settings = await _version_graph(
        store, org_id, slug, data.version or workflow['latest_version']
    )
    errors = [
        i
        for i in validation.validate(wf_graph, settings).issues
        if i.severity == 'error'
    ]
    if errors:
        raise fastapi.HTTPException(
            status_code=422,
            detail={
                'error': 'validation_failed',
                'issues': [i.model_dump() for i in errors],
            },
        )
    return simulate(wf_graph, data.trigger, data.ports)


def simulate(
    wf_graph: wf.Graph, trigger_id: str | None, picked: dict[str, int]
) -> TestRunResult:
    """Walk ``wf_graph`` from a trigger with sample outputs."""
    triggers = [
        n.id for n in wf_graph.nodes if registry.require(n.type).trigger
    ]
    if not triggers:
        raise fastapi.HTTPException(
            status_code=422, detail='The workflow has no trigger'
        )
    start = trigger_id or triggers[0]
    if start not in triggers:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No trigger {start!r}'
        )
    walker = _Simulation(wf_graph, picked)
    walker.status.update(dict.fromkeys(triggers, 'skipped'))
    walker.run(start)
    return TestRunResult(
        steps=walker.steps,
        skipped=walker.skipped + [t for t in triggers if t != start],
    )


class _Simulation:
    """The walk of a test run.

    A for_each step runs its body for one sample item, then takes
    ``Done``, or the port the person picks. The steps of the item are
    reported under the ids of their nodes.
    """

    def __init__(self, wf_graph: wf.Graph, picked: dict[str, int]) -> None:
        self.graph = wf_graph
        self.picked = picked
        self.nodes = {n.id: n for n in wf_graph.nodes}
        self.bodies = walk.bodies(wf_graph)
        in_body = {n for body in self.bodies.values() for n in body}
        self.status: dict[str, str] = {
            n: 'pending' for n in self.nodes if n not in in_body
        }
        self.ports: dict[str, int | None] = {}
        self.steps: list[TestRunStep] = []
        self.skipped: list[str] = []

    def run(self, start: str) -> None:
        self._record(start, self.picked.get(start, 0))
        while True:
            for loop_id, body in self.bodies.items():
                if self.status.get(loop_id) == 'running' and walk.item_done(
                    body, 0, self.status
                ):
                    self._record(loop_id, self.picked.get(loop_id) or 1)
            view, status, ports = walk.expand(
                self.graph, self.status, self.ports
            )
            ready, skipped = walk.advance(view, status, ports)
            self.status.update(dict.fromkeys(skipped, 'skipped'))
            for row_id in skipped:
                # A skipped for_each step never runs its body.
                self.skipped += [
                    walk.node_of(row_id, self.graph),
                    *self.bodies.get(row_id, []),
                ]
            if skipped:
                continue
            if not ready:
                return
            if ready[0] in self.bodies:
                self.status[ready[0]] = 'running'
                self.status.update(
                    (walk.item_id(n, 0), 'pending')
                    for n in self.bodies[ready[0]]
                )
            else:
                node_id = walk.node_of(ready[0], self.graph)
                self._record(ready[0], self.picked.get(node_id, 0))

    def _record(self, row_id: str, port: int) -> None:
        node = self.nodes[walk.node_of(row_id, self.graph)]
        step = registry.require(node.type)
        names = step.ports_for(node.params)
        if not 0 <= port < len(names):
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'{node.title} has no output {port}',
            )
        self.status[row_id], self.ports[row_id] = 'succeeded', port
        self.steps.append(
            TestRunStep(
                node_id=node.id,
                key=node.key,
                type=node.type,
                title=node.title,
                output=step.sample_output,
                port=port,
                port_name=names[port],
            )
        )
