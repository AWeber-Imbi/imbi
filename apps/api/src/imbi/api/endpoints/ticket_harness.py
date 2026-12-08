"""Harness-facing agent task endpoints (ADR 0020).

A harness is the process that runs an agent. It works a task through
these routes: it opens a session, heartbeats, writes events, reports
model usage, opens requests, and sets the terminal outcome.

Only the service account of the task's agent can call these routes.
Every other caller, people included, gets ``403``. The router is
mounted with :func:`imbi.api.harness.auth.harness_member_org_id`, so
the service account must also be a member of the organization.

A runner calls them with the agent token of its claim (ADR 0022). That
token works only for the tasks of its chain, in its organization, while
the chain attempt is current; an older attempt gets ``401
stale_attempt``. While a runner holds a chain, its tasks refuse every
other credential with ``403 chain_pinned``.

A closed task refuses every write with ``409 task_closed``. Errors that
a harness branches on have a ``detail.error`` code.

Imbi stores payloads as the harness sends them. The harness redacts
them before it sends them (CC8); Imbi does not redact again.

A ``turn`` or ``tool.called`` payload can be up to
:data:`MAX_LARGE_PAYLOAD_BYTES`. The harness splits a larger one into
continuation events with the same ``call_id`` and ``part`` and
``parts``. Every other payload is limited to :data:`MAX_PAYLOAD_BYTES`.
Not in this version: larger payloads are refused rather than moved to
object storage.
"""

import dataclasses
import datetime
import decimal
import logging
import typing
import uuid

import fastapi
import jsonschema
import orjson
import pydantic

from imbi.api import harness, scoring, tickets
from imbi.api.auth import autonomous
from imbi.api.endpoints import tickets as tasks_api
from imbi.api.harness import auth as harness_auth
from imbi.api.harness import store as harness_store
from imbi.api.tickets import announce
from imbi.api.tickets import store as task_store
from imbi.common import graph, models
from imbi.common.workflows.registry import agent as agent_step

#: The largest inline event payload, in bytes of JSON.
MAX_PAYLOAD_BYTES = tasks_api.MAX_PAYLOAD_BYTES
#: The largest ``turn`` or ``tool.called`` payload (ADR 0022).
MAX_LARGE_PAYLOAD_BYTES = 1024 * 1024
#: The largest payload total of one batch of events.
MAX_BATCH_PAYLOAD_BYTES = 4 * MAX_LARGE_PAYLOAD_BYTES
#: The event types that can have a large payload and continuations.
LARGE_EVENT_TYPES = frozenset({'turn', 'tool.called'})
#: The most continuation parts of one call.
MAX_PARTS = 1000
#: The largest ``structured_output`` of an outcome, in bytes of JSON.
MAX_STRUCTURED_OUTPUT_BYTES = 256 * 1024

#: The event types that a harness writes. Imbi writes all others.
HarnessEventType = typing.Literal[
    'turn', 'tool.called', 'phase.changed', 'todos.updated', 'check.reported'
]

#: An outcome reason: a lower-case slug.
_REASON_PATTERN = r'^[a-z0-9][a-z0-9_.-]*$'

#: The actor of the events that Imbi writes when it enforces a limit.
_SYSTEM = tickets.Actor('system', 'imbi', 'harness')


# --- Schemas -----------------------------------------------------------


class SessionOpen(pydantic.BaseModel):
    session_key: str = pydantic.Field(
        min_length=1,
        max_length=200,
        description='A repeat with the same key returns the first session.',
    )
    harness_instance: str | None = pydantic.Field(default=None, max_length=200)


class SessionClose(pydantic.BaseModel):
    reason: str = pydantic.Field(min_length=1, max_length=200)


class HarnessEvent(pydantic.BaseModel):
    """One event in the envelope of ADR 0020."""

    event_id: uuid.UUID = pydantic.Field(
        description=(
            'Picked by the harness. An event that the task already has '
            'is a duplicate and is not written again.'
        )
    )
    type: HarnessEventType
    schema_version: int = pydantic.Field(default=1, ge=1)
    actor_kind: typing.Literal['agent', 'subagent'] = 'agent'
    actor_id: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='Defaults to the id of the agent.',
    )
    at: pydantic.AwareDatetime | None = pydantic.Field(
        default=None, description='When it happened. Defaults to now.'
    )
    payload: dict[str, typing.Any] = pydantic.Field(default_factory=dict)

    @pydantic.model_validator(mode='after')
    def _phase_has_name(self) -> typing.Self:
        phase = self.payload.get('phase')
        if self.type == 'phase.changed' and not (
            isinstance(phase, str) and phase
        ):
            raise ValueError('phase.changed needs a payload.phase string')
        return self

    @pydantic.model_validator(mode='after')
    def _check_continuation(self) -> typing.Self:
        """A continuation has ``call_id`` and ``1 <= part <= parts``."""
        payload = self.payload
        if 'part' not in payload and 'parts' not in payload:
            return self
        if self.type not in LARGE_EVENT_TYPES:
            raise ValueError(f'{self.type} cannot have parts')
        call_id, part, parts = (
            payload.get('call_id'),
            payload.get('part'),
            payload.get('parts'),
        )
        if not (isinstance(call_id, str) and call_id):
            raise ValueError('a continuation needs a payload.call_id string')
        if not (
            type(part) is int
            and type(parts) is int
            and 1 <= part <= parts <= MAX_PARTS
        ):
            raise ValueError(
                f'a continuation needs integers 1 <= part <= parts <= '
                f'{MAX_PARTS}'
            )
        return self


class EventBatch(pydantic.BaseModel):
    session_id: uuid.UUID | None = None
    events: list[HarnessEvent] = pydantic.Field(min_length=1, max_length=100)


class UsageReport(pydantic.BaseModel):
    """One model call. Imbi computes the cost from the AI model catalog."""

    model_config = pydantic.ConfigDict(protected_namespaces=())

    idempotency_key: str = pydantic.Field(
        min_length=1,
        max_length=200,
        description='A repeat with the same key returns the first report.',
    )
    model_id: str = pydantic.Field(
        min_length=1,
        max_length=200,
        description='The catalog slug or the model id sent to the provider.',
    )
    tokens_in: int | None = pydantic.Field(
        default=None,
        ge=0,
        description=(
            'Uncached input tokens only. Do not include the tokens in'
            ' cache_read_tokens or cache_write_tokens.'
        ),
    )
    tokens_out: int | None = pydantic.Field(
        default=None, ge=0, description='Output tokens.'
    )
    cache_read_tokens: int | None = pydantic.Field(
        default=None, ge=0, description='Input tokens read from the cache.'
    )
    cache_write_tokens: int | None = pydantic.Field(
        default=None, ge=0, description='Input tokens written to the cache.'
    )
    cache_write_1h_tokens: int | None = pydantic.Field(
        default=None,
        ge=0,
        description=(
            'The part of cache_write_tokens written with the 1-hour cache'
            ' TTL. The remainder uses the 5-minute write price.'
        ),
    )
    session_id: uuid.UUID | None = None
    message_id: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "The message id of the model's reply. The task events of"
            ' that reply have it too.'
        ),
    )

    @pydantic.model_validator(mode='after')
    def _long_writes_in_writes(self) -> typing.Self:
        if (self.cache_write_1h_tokens or 0) > (self.cache_write_tokens or 0):
            raise ValueError(
                'cache_write_1h_tokens must not exceed cache_write_tokens'
            )
        return self


class AppendEventsResponse(pydantic.BaseModel):
    #: The events written, with their seqs.
    written: list[tasks_api.AgentTaskEventResponse]
    #: The ids of the events that the task already had.
    duplicates: list[uuid.UUID]


class RequestCreate(pydantic.BaseModel):
    kind: typing.Literal['feedback', 'approval']
    title: str = pydantic.Field(min_length=1, max_length=500)
    why: str | None = None
    options: list[typing.Any] | None = None
    artifacts: list[typing.Any] | None = None
    artifact_digests: list[str] | None = pydantic.Field(
        default=None,
        description='Required for an approval: what the approval binds to.',
    )
    expires_at: pydantic.AwareDatetime | None = None
    session_id: uuid.UUID | None = None
    request_key: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            'A repeat with the same key returns the first request of the task.'
        ),
    )

    @pydantic.model_validator(mode='after')
    def _check(self) -> typing.Self:
        if self.kind == 'approval' and not self.artifact_digests:
            raise ValueError('an approval needs artifact_digests')
        if self.expires_at is not None and self.expires_at <= (
            datetime.datetime.now(datetime.UTC)
        ):
            raise ValueError('expires_at must be in the future')
        return self


class OutcomeSet(pydantic.BaseModel):
    outcome: task_store.Outcome
    reason: str | None = pydantic.Field(
        default=None,
        max_length=100,
        pattern=_REASON_PATTERN,
        description='A slug. Required for every outcome but done_acted.',
    )
    structured_output: dict[str, typing.Any] | None = pydantic.Field(
        default=None,
        description='The structured output that the agent returned, for '
        'a task with an output schema.',
    )

    @pydantic.model_validator(mode='after')
    def _reason_required(self) -> typing.Self:
        if self.outcome != 'done_acted' and not self.reason:
            raise ValueError(f'outcome {self.outcome} needs a reason')
        return self


class HandOffSet(pydantic.BaseModel):
    """The person who gets the ticket of an agent (ADR 0028)."""

    assignee: pydantic.EmailStr | None = pydantic.Field(
        default=None,
        description='The email of a person in the org. The owner of the '
        'ticket when not set.',
    )
    note: str = pydantic.Field(
        min_length=1,
        max_length=tasks_api.MAX_TEXT_LENGTH,
        description='What the person must do, and why.',
    )


class TaskState(pydantic.BaseModel):
    """What a harness reads at each turn boundary."""

    short_id: str
    status: task_store.Status
    control: task_store.Control
    phase: str | None = None
    outcome: str | None = None
    outcome_reason: str | None = None
    #: The ``seq`` of the newest event.
    last_seq: int
    budget: decimal.Decimal | None = None
    cost_total: decimal.Decimal
    #: ``budget`` less ``cost_total``. ``None`` when there is no budget.
    budget_remaining: decimal.Decimal | None = None


class SessionResponse(pydantic.BaseModel):
    id: uuid.UUID
    session_key: str | None = None
    harness_instance: str | None = None
    opened_at: datetime.datetime
    heartbeat_at: datetime.datetime | None = None
    closed_at: datetime.datetime | None = None
    close_reason: str | None = None


class SessionOpenResponse(pydantic.BaseModel):
    session: SessionResponse
    task: TaskState


class UsageResponse(pydantic.BaseModel):
    """The budget ledger row of a report, and the task after it.

    A ``None`` token count was not measured. A ``None`` cost is unknown:
    the model or a price it needs is not in the catalog.
    """

    model_config = pydantic.ConfigDict(protected_namespaces=())

    id: uuid.UUID
    idempotency_key: str
    model_id: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    input_cost_per_million: decimal.Decimal | None = None
    output_cost_per_million: decimal.Decimal | None = None
    cache_read_cost_per_million: decimal.Decimal | None = None
    cache_write_cost_per_million: decimal.Decimal | None = None
    cache_write_1h_cost_per_million: decimal.Decimal | None = None
    cost: decimal.Decimal | None = None
    recorded_at: datetime.datetime
    task: TaskState


class RequestOpenResponse(pydantic.BaseModel):
    request: tasks_api.RequestResponse
    task: TaskState


# --- Helpers -----------------------------------------------------------

LOGGER = logging.getLogger(__name__)

#: The agent of a ticket, its team, and the team of the ticket's first
#: project, for the Slack post of a request. A team with no channel, or
#: an empty channel, uses its slug.
_REQUEST_ROUTING_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
OPTIONAL MATCH (a)-[:OWNED_BY]->(t:Team)
OPTIONAL MATCH (:Project {{id: {project_id}}})-[:OWNED_BY]->(p:Team)
RETURN a.name AS name, a.settings AS settings,
       a.slack_channel AS slack_channel,
       CASE WHEN coalesce(t.slack_channel, '') = '' THEN t.slug
            ELSE t.slack_channel END AS agent_team_channel,
       CASE WHEN coalesce(p.slack_channel, '') = '' THEN p.slug
            ELSE p.slack_channel END AS project_team_channel
"""
_REQUEST_ROUTING_COLUMNS = [
    'name',
    'settings',
    'slack_channel',
    'agent_team_channel',
    'project_team_channel',
]

_AGENT_SETTINGS_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
RETURN a.settings AS settings
"""

#: The AIModel id, slug, spend cap, and prices of a price match.
_PRICE_RETURN: typing.LiteralString = """
RETURN m.id AS id, m.slug AS slug,
       (m.slug = {model} OR m.model_id = {model}) AS named,
       m.monthly_spend_cap AS monthly_spend_cap,
       m.input_cost_per_million AS input_cost_per_million,
       m.output_cost_per_million AS output_cost_per_million,
       m.cache_read_cost_per_million AS cache_read_cost_per_million,
       m.cache_write_cost_per_million AS cache_write_cost_per_million,
       m.cache_write_1h_cost_per_million AS cache_write_1h_cost_per_million
"""

#: A model of the organization by catalog slug or by provider model id.
_MODEL_PRICES_QUERY: typing.LiteralString = (
    """
MATCH (m:AIModel)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE m.slug = {model} OR m.model_id = {model}"""
    + _PRICE_RETURN
)

#: The models of the AI provider that the claim pinned on the task, and
#: the pinned model by its id: an operator can change its provider model
#: id while the task runs.
_PROVIDER_PRICES_QUERY: typing.LiteralString = (
    """
MATCH (m:AIModel)-[:SERVED_BY]->(:AIProvider {{id: {provider_id}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE m.id = {ai_model_id} OR m.slug = {model} OR m.model_id = {model}"""
    + _PRICE_RETURN
)

_PRICE_COLUMNS = (
    'input_cost_per_million',
    'output_cost_per_million',
    'cache_read_cost_per_million',
    'cache_write_cost_per_million',
    'cache_write_1h_cost_per_million',
)


async def _harness_task(
    org_id: harness_auth.HarnessOrgId,
    short_id: str,
    store: tickets.Store,
    runners: harness.Store,
    caller: harness_auth.Caller,
) -> dict[str, typing.Any]:
    """Return the task when the caller is the service account of its agent.

    With an agent token, the task must be in the chain of the token.
    With another credential, no runner may hold the chain of the task.

    Raises:
        403: The caller is not the service account of the task's agent
            (``agent_task_forbidden``), the task is not in the chain of
            the agent token (``chain_forbidden``), or a runner holds the
            chain of the task (``chain_pinned``).
        404: No such task.

    """
    task = await store.get(org_id, short_id.upper())
    if task is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        )
    auth = caller.auth
    account = auth.service_account
    if account is None or account.id != task['service_account_id']:
        raise autonomous.forbidden(
            'agent_task_forbidden',
            (
                f'Principal {auth.principal_name!r} is not the service '
                f'account of the agent of task {task["short_id"]}.'
            ),
        )
    chain_id = task['chain_id'] or task['id']
    if caller.grant is not None:
        if caller.grant.chain_id != chain_id:
            raise autonomous.forbidden(
                'chain_forbidden',
                f'Task {task["short_id"]} is not in the chain of the token.',
            )
    else:
        chain = await runners.chain(chain_id)
        if chain is not None and chain['state'] in harness_store.PINNED:
            raise autonomous.forbidden(
                'chain_pinned',
                f'A runner holds the chain of task {task["short_id"]}; '
                'only its agent token can change it.',
            )
    return task


#: The task in the path, after the caller is checked.
HarnessTask = typing.Annotated[
    dict[str, typing.Any], fastapi.Depends(_harness_task)
]


def _agent_actor(task: dict[str, typing.Any]) -> tickets.Actor:
    return tickets.Actor('agent', task['agent_id'], 'harness')


async def _agent_settings(
    db: graph.Graph, agent_id: str
) -> models.AgentSettings:
    """Return the settings of the agent; defaults when it is gone."""
    records = await db.execute(
        _AGENT_SETTINGS_QUERY, {'id': agent_id}, ['settings']
    )
    return _parse_settings(
        graph.parse_agtype(records[0]['settings']) if records else None
    )


def _parse_settings(raw: typing.Any) -> models.AgentSettings:
    """Return agent settings from a parsed graph value; defaults when
    there is none."""
    if isinstance(raw, str):
        return models.AgentSettings.model_validate_json(raw)
    return models.AgentSettings.model_validate(raw or {})


type _Priced = tuple[
    str | None, decimal.Decimal | None, dict[str, decimal.Decimal | None]
]


def _decimal(value: typing.Any) -> decimal.Decimal | None:
    return None if value is None else decimal.Decimal(str(value))


async def _model_prices(
    db: graph.Graph, org_id: str, model: str, task: dict[str, typing.Any]
) -> _Priced | None:
    """Return the AIModel id, the monthly spend cap, and the prices of a
    model; ``None`` when it is unknown.

    A task that a claim pinned (ADR 0022 amendment) reads only the
    models of its AI provider, and its pinned model wins. A task with no
    pin reads the catalog of the organization. Then a slug match wins.
    When no model of the provider has the reported name, the pinned
    model gives the prices: an operator changed its provider model id
    after the claim. When only provider model ids match, the model with
    the first slug
    gives the prices. When more than one model has the provider model
    id, the report does not tell which model made the call, so no
    AIModel id and no spend cap are returned: the spend is not charged
    to a model that possibly did not make it.
    """
    provider_id = task.get('ai_provider_id')
    pinned_id = task.get('ai_model_id')
    records = await db.execute(
        _MODEL_PRICES_QUERY if provider_id is None else _PROVIDER_PRICES_QUERY,
        {
            'model': model,
            'org_id': org_id,
            'provider_id': provider_id,
            'ai_model_id': pinned_id,
        },
        ['id', 'slug', 'named', 'monthly_spend_cap', *_PRICE_COLUMNS],
    )
    rows = [
        {key: graph.parse_agtype(value) for key, value in record.items()}
        for record in records
    ]
    pinned = next((r for r in rows if r['id'] == pinned_id), None)
    rows = [r for r in rows if r['named']]
    if pinned is not None and (pinned['named'] or not rows):
        rows = [pinned]
    if not rows:
        return None
    match = next(
        (r for r in rows if r['id'] == pinned_id),
        next((r for r in rows if r['slug'] == model), None),
    )
    row = match or min(rows, key=lambda r: str(r['slug']))
    if match is None and len(rows) > 1:
        LOGGER.warning(
            'Usage for %r matches %d AI models; not charged to a model',
            model,
            len(rows),
        )
        return (
            None,
            None,
            {column: _decimal(row[column]) for column in _PRICE_COLUMNS},
        )
    return (
        row['id'],
        _decimal(row['monthly_spend_cap']),
        {column: _decimal(row[column]) for column in _PRICE_COLUMNS},
    )


def task_state(task: dict[str, typing.Any]) -> TaskState:
    """Return the harness view of a task row."""
    budget: decimal.Decimal | None = task['budget']
    return TaskState(
        short_id=task['short_id'],
        status=task['status'],
        control=task['control'],
        phase=task['phase'],
        outcome=task['outcome'],
        outcome_reason=task['outcome_reason'],
        last_seq=task['last_seq'],
        budget=budget,
        cost_total=task['cost_total'],
        budget_remaining=(
            None if budget is None else budget - task['cost_total']
        ),
    )


def _conflict(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': error, 'message': message}
    )


_STORE_ERRORS = (
    tickets.TaskNotFound,
    tickets.SessionNotFound,
    tickets.TaskClosed,
    tickets.CancelPending,
    tickets.SessionClosed,
    tickets.ConcurrencyLimit,
    tickets.EventIdConflict,
    tickets.RequestKeyConflict,
    tickets.TicketHeld,
)


def _translate(err: Exception, short_id: str) -> fastapi.HTTPException:
    """Return the HTTP error of a store error in :data:`_STORE_ERRORS`."""
    if isinstance(err, tickets.TaskNotFound):
        return fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        )
    if isinstance(err, tickets.SessionNotFound):
        return fastapi.HTTPException(
            status_code=404, detail=f'Session {err} not found'
        )
    if isinstance(err, tickets.TaskClosed):
        return _conflict('task_closed', f'Task {short_id} is closed')
    if isinstance(err, tickets.CancelPending):
        return _conflict(
            'task_cancelled', f'Task {short_id} has control cancel'
        )
    if isinstance(err, tickets.SessionClosed):
        return _conflict('session_closed', f'Session {err} is closed')
    if isinstance(err, tickets.EventIdConflict):
        return _conflict(
            'event_id_conflict', 'Another task has an event with this id'
        )
    if isinstance(err, tickets.TicketHeld):
        return _conflict(
            'task_held', f'Task {short_id} is held by a gating prerequisite'
        )
    if isinstance(err, tickets.RequestKeyConflict):
        return _conflict(
            'request_key_conflict',
            f'Request {err} has other artifact_digests; use a new key',
        )
    return _conflict(
        'concurrency_limit',
        'The agent has its maximum number of open sessions',
    )


# --- Endpoints ---------------------------------------------------------

ticket_harness_router = fastapi.APIRouter(tags=['Agent Task Harness'])


@ticket_harness_router.post(
    '/{short_id}/sessions',
    status_code=201,
    response_model=SessionOpenResponse,
    responses={
        200: {
            'model': SessionOpenResponse,
            'description': (
                'A session with this session key exists; it is returned.'
            ),
        },
    },
)
async def open_agent_task_session(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    data: SessionOpen,
    response: fastapi.Response,
    db: graph.Pool,
    store: tickets.Store,
) -> SessionOpenResponse:
    """Open a harness session on a task.

    A repeat with the same ``session_key`` returns the first session
    with status 200. A new session moves a ``queued`` task to
    ``running``, as it does a ``blocked`` task with no open request.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task.
        409: ``task_closed``, ``task_cancelled`` (control is cancel),
            ``task_held`` (a gating prerequisite is open), or
            ``concurrency_limit`` (``settings.max_concurrent_tasks``
            other tasks of the agent have an open session).

    """
    settings = await _agent_settings(db, task['agent_id'])
    try:
        row, session, created = await store.open_session(
            org_id,
            task['short_id'],
            key=data.session_key,
            harness_instance=data.harness_instance,
            max_concurrent=settings.max_concurrent_tasks,
            actor=_agent_actor(task),
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    if not created:
        response.status_code = 200
    return SessionOpenResponse(
        session=SessionResponse.model_validate(session),
        task=task_state(row),
    )


@ticket_harness_router.post(
    '/{short_id}/sessions/{session_id}/heartbeat', response_model=TaskState
)
async def heartbeat_agent_task_session(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    session_id: uuid.UUID,
    db: graph.Pool,
    store: tickets.Store,
) -> TaskState:
    """Record a heartbeat; return the control value, seq, and budget.

    When the task has run longer than the agent's
    ``settings.task_timeout_seconds`` since its first session after its
    last handoff opened,
    the task closes with ``exceeded_ceiling`` (reason ``task_timeout``)
    and the response has the closed status.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed`` or ``session_closed``.

    """
    settings = await _agent_settings(db, task['agent_id'])
    try:
        row = await store.heartbeat(
            org_id,
            task['short_id'],
            session_id,
            timeout_seconds=settings.task_timeout_seconds,
            system=_SYSTEM,
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    return task_state(row)


@ticket_harness_router.post(
    '/{short_id}/sessions/{session_id}/close', response_model=TaskState
)
async def close_agent_task_session(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    session_id: uuid.UUID,
    data: SessionClose,
    store: tickets.Store,
) -> TaskState:
    """Close a session. Closing a closed session changes nothing.

    When no session remains open, the status follows the control value:
    ``pause`` makes the task ``paused``, ``run`` puts a ``running`` task
    back to ``queued``, and ``cancel`` closes it.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed``.

    """
    try:
        row = await store.close_session(
            org_id,
            task['short_id'],
            session_id,
            data.reason,
            _agent_actor(task),
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    return task_state(row)


@ticket_harness_router.post(
    '/{short_id}/sessions/{session_id}/hand-off', response_model=TaskState
)
async def hand_off_agent_task_session(
    org_slug: str,
    org_id: harness_auth.HarnessOrgId,
    short_id: str,
    session_id: uuid.UUID,
    data: HandOffSet,
    db: graph.Pool,
    store: tickets.Store,
    runners: harness.Store,
    caller: harness_auth.Caller,
) -> TaskState:
    """Hand the task of the session to a person, and end the session
    (ADR 0028).

    Every open session closes with the reason ``handed_off``, and the
    ticket becomes a person ticket, ``open`` (``held`` stays ``held``),
    in the same write. Open requests close as ``withdrawn``. The runner
    keeps the chain; the ticket is not claimed again until it goes back
    to an agent.

    A repeat with the agent token of the chain, after the handoff of the
    session committed, returns the state of the ticket: the harness
    repeats a call whose response it lost.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed``, ``session_closed``, or ``task_cancelled``.
        422: The person is not in the org.

    """
    try:
        task = await _harness_task(org_id, short_id, store, runners, caller)
    except fastapi.HTTPException:
        done = await store.handed_off(org_id, short_id.upper(), session_id)
        if (
            done is None
            or caller.grant is None
            or caller.grant.chain_id != (done['chain_id'] or done['id'])
            or (done['assignee'] or '').lower()
            != (data.assignee or done['owner']).lower()
        ):
            raise
        return task_state(done)
    person = await tasks_api.person_assignee(
        db, org_slug, data.assignee or task['owner']
    )
    try:
        row = await store.hand_off(
            org_id,
            task['short_id'],
            dataclasses.replace(person, note=data.note),
            _agent_actor(task),
            session_id=session_id,
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    return task_state(row)


@ticket_harness_router.post(
    '/{short_id}/events',
    status_code=201,
    response_model=AppendEventsResponse,
    responses={
        200: {
            'model': AppendEventsResponse,
            'description': 'All events in the batch are duplicates.',
        },
    },
)
async def append_agent_task_events(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    data: EventBatch,
    response: fastapi.Response,
    store: tickets.Store,
) -> AppendEventsResponse:
    """Write a batch of harness events, in order.

    The harness writes only ``turn``, ``tool.called``,
    ``phase.changed``, ``todos.updated``, and ``check.reported``. A
    ``phase.changed`` event also sets the phase of the task.

    Each event has an ``event_id`` that the harness picks. An event that
    the task already has is not written again and takes no seq; its id
    is in ``duplicates``. The status is 200 when nothing was written.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed``, ``session_closed``, or
            ``event_id_conflict`` (another task has the event id).
        413: A payload is larger than its limit
            (:data:`MAX_LARGE_PAYLOAD_BYTES` for ``turn`` and
            ``tool.called``, else :data:`MAX_PAYLOAD_BYTES`), or the
            batch is larger than :data:`MAX_BATCH_PAYLOAD_BYTES`.
        422: An event type that Imbi writes, a bad envelope, or a bad
            continuation (``call_id``, ``part``, ``parts``).

    """
    total = 0
    for index, event in enumerate(data.events):
        total += tasks_api.check_payload_size(
            f'The payload of event {index}',
            event.payload,
            MAX_LARGE_PAYLOAD_BYTES
            if event.type in LARGE_EVENT_TYPES
            else MAX_PAYLOAD_BYTES,
        )
    if total > MAX_BATCH_PAYLOAD_BYTES:
        raise fastapi.HTTPException(
            status_code=413,
            detail={
                'error': 'payload_too_large',
                'message': (
                    f'The batch is {total} bytes; the limit is '
                    f'{MAX_BATCH_PAYLOAD_BYTES}'
                ),
            },
        )
    try:
        _row, written, duplicates = await store.append_events(
            org_id,
            task['short_id'],
            [
                tickets.NewEvent(
                    event_id=event.event_id,
                    type=event.type,
                    payload=event.payload,
                    actor=tickets.Actor(
                        event.actor_kind,
                        event.actor_id or task['agent_id'],
                        'harness',
                    ),
                    schema_version=event.schema_version,
                    at=event.at,
                )
                for event in data.events
            ],
            data.session_id,
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    if not written:
        response.status_code = 200
    return AppendEventsResponse.model_validate(
        {'written': written, 'duplicates': duplicates}
    )


@ticket_harness_router.post(
    '/{short_id}/usage',
    status_code=201,
    response_model=UsageResponse,
    responses={
        200: {
            'model': UsageResponse,
            'description': (
                'A report with this idempotency key exists; it is returned.'
            ),
        },
    },
)
async def report_agent_task_usage(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    data: UsageReport,
    response: fastapi.Response,
    db: graph.Pool,
    store: tickets.Store,
) -> UsageResponse:
    """Report the tokens of one model call; return the remaining budget.

    Imbi prices the report from the AI model catalog and records the
    prices it used. A report with no token counts is unmeasured, and an
    unknown model has no cost; both are still recorded. When the cost
    total passes the budget, the task closes with ``exceeded_ceiling``
    (reason ``budget``). When the month-to-date spend of the model
    reaches its monthly spend cap, the task closes with
    ``exceeded_ceiling`` (reason ``spend_cap``). A repeat with the same
    ``idempotency_key`` returns the first report with status 200.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed`` or ``session_closed``.

    """
    ai_model_id, spend_cap, prices = await _model_prices(
        db, org_id, data.model_id, task
    ) or (None, None, None)
    try:
        row, ledger, created = await store.report_usage(
            org_id,
            task['short_id'],
            tickets.Usage(
                idempotency_key=data.idempotency_key,
                model_id=data.model_id,
                tokens_in=data.tokens_in,
                tokens_out=data.tokens_out,
                cache_read_tokens=data.cache_read_tokens,
                cache_write_tokens=data.cache_write_tokens,
                cache_write_1h_tokens=data.cache_write_1h_tokens,
                session_id=data.session_id,
                message_id=data.message_id,
            ),
            prices,
            ai_model_id=ai_model_id,
            spend_cap=spend_cap,
            actor=_agent_actor(task),
            system=_SYSTEM,
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    if not created:
        response.status_code = 200
    return UsageResponse.model_validate({**ledger, 'task': task_state(row)})


@ticket_harness_router.post(
    '/{short_id}/requests',
    status_code=201,
    response_model=RequestOpenResponse,
    responses={
        200: {
            'model': RequestOpenResponse,
            'description': (
                'A request with this request key exists; it is returned.'
            ),
        },
    },
)
async def open_agent_task_request(
    org_id: harness_auth.HarnessOrgId,
    org_slug: str,
    task: HarnessTask,
    data: RequestCreate,
    response: fastapi.Response,
    store: tickets.Store,
    db: graph.Pool,
    valkey_client: scoring.OptionalValkeyClient,
) -> RequestOpenResponse:
    """Ask a person for feedback or an approval; block the task.

    A repeat with the same ``request_key`` returns the first request
    with status 200, resolved or not. Changed ``artifact_digests`` need a
    new key (I3).

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task or session.
        409: ``task_closed``, ``session_closed``, or
            ``request_key_conflict`` (the request with the key has other
            ``artifact_digests``).
        413: The request content is larger than
            :data:`MAX_PAYLOAD_BYTES`.
        422: An approval with no ``artifact_digests``, or an
            ``expires_at`` that is not in the future.

    """
    tasks_api.check_payload_size('The request', data.model_dump(mode='json'))
    sla, escalation = await _request_routing(db, org_slug, task)
    try:
        row, request, created = await store.open_request(
            org_id,
            task['short_id'],
            tickets.NewRequest(
                kind=data.kind,
                title=data.title,
                why=data.why,
                options=data.options,
                artifacts=data.artifacts,
                artifact_digests=data.artifact_digests,
                expires_at=data.expires_at,
                session_id=data.session_id,
                request_key=data.request_key,
                escalate_after=sla,
                escalation=escalation if sla else None,
            ),
            _agent_actor(task),
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    if created:
        await announce.publish(
            valkey_client, announce.entry(row, request, escalation)
        )
    else:
        response.status_code = 200
    return RequestOpenResponse(
        request=tasks_api.RequestResponse.model_validate(request),
        task=task_state(row),
    )


async def _request_routing(
    db: graph.Graph, org_slug: str, task: dict[str, typing.Any]
) -> tuple[datetime.timedelta | None, dict[str, typing.Any]]:
    """Return the agent's response SLA and where a request of ``task``
    goes after it.

    The channel is the team channel of the first project of the ticket,
    else the agent's Slack channel, else the agent team's channel. This
    is best effort: when the graph fails, there is no SLA and no
    channel, and the request goes to the person only.
    """
    projects: list[dict[str, typing.Any]] = task.get('projects') or []
    try:
        records = await db.execute(
            _REQUEST_ROUTING_QUERY,
            {
                'id': task['agent_id'],
                'project_id': projects[0]['project_id'] if projects else None,
            },
            _REQUEST_ROUTING_COLUMNS,
        )
        row = (
            {k: graph.parse_agtype(v) for k, v in records[0].items()}
            if records
            else {}
        )
        sla = _parse_settings(row.get('settings')).response_sla
    except Exception:
        LOGGER.exception(
            'Could not route the requests of %s', task['short_id']
        )
        row, sla = {}, None
    escalation = {
        'org_slug': org_slug,
        'agent_name': row.get('name'),
        'slack_channel': (
            row.get('project_team_channel')
            or row.get('slack_channel')
            or row.get('agent_team_channel')
        ),
    }
    return (models.parse_duration(sla) if sla else None), escalation


def _check_structured_output(
    task: dict[str, typing.Any], output: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Return ``output`` with its enum values in the case of the schema.

    Raise when ``output`` is too large or does not match the schema.
    Later workflow steps use the output as the step result, so Imbi
    does not trust the harness to have validated it. The ``format``
    keyword is not checked, which matches what the Agent SDK accepts.
    """
    schema = task['output_schema']
    if schema is None:
        raise _invalid_output(f'Task {task["short_id"]} has no output_schema')
    # The SDK may not keep enum case (#689), so match it before checking.
    # Measure after the match: a case change can make a string longer.
    output = agent_step.match_enum_case(schema, output)
    try:
        size = len(orjson.dumps(output))
    except orjson.JSONEncodeError as err:  # e.g. an integer over 64 bits
        raise _invalid_output(f'structured_output: {err}') from err
    if size > MAX_STRUCTURED_OUTPUT_BYTES:
        raise _invalid_output(
            f'structured_output is {size} bytes;'
            f' the limit is {MAX_STRUCTURED_OUTPUT_BYTES}'
        )
    try:
        jsonschema.validate(output, schema)
    except (jsonschema.ValidationError, jsonschema.SchemaError) as err:
        raise _invalid_output(f'structured_output: {err.message}') from err
    return output


def _invalid_output(message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422,
        detail={'error': 'invalid_structured_output', 'message': message},
    )


@ticket_harness_router.post('/{short_id}/outcome', response_model=TaskState)
async def set_agent_task_outcome(
    org_id: harness_auth.HarnessOrgId,
    task: HarnessTask,
    data: OutcomeSet,
    store: tickets.Store,
) -> TaskState:
    """Close the task with a terminal outcome (F5).

    Every open session closes. Every outcome but ``done_acted`` needs a
    slug ``reason``. Per-outcome reason lists (F6) are not checked yet.

    Raises:
        403: The caller is not the service account of the task's agent.
        404: No such task.
        409: ``task_closed``.
        422: Not an F5 outcome, or no reason.
            ``invalid_structured_output``: ``structured_output`` does
            not match the ``output_schema`` of the task, the task has
            no ``output_schema``, or ``structured_output`` is larger
            than :data:`MAX_STRUCTURED_OUTPUT_BYTES` or is not JSON.

    """
    output = data.structured_output
    if output is not None:
        output = _check_structured_output(task, output)
    try:
        row = await store.set_outcome(
            org_id,
            task['short_id'],
            data.outcome,
            data.reason,
            _agent_actor(task),
            output,
            agent_id=task['agent_id'],
        )
    except _STORE_ERRORS as err:
        raise _translate(err, task['short_id']) from err
    return task_state(row)
