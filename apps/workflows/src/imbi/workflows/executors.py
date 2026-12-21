"""Step executors (ADR 0021).

Each executor runs one call of one step and returns an
:class:`Outcome`. A step that spans claims (a wait, a deployment that
rolls out) returns ``resume_at`` and its progress in ``state``; the
engine calls it again with that state when the run is due.

Deploy, release, rollback, email, and Slack go through imbi-api as the
``imbi-workflows`` service account, so the bounds of ADR 0017 apply to
deployments, imbi-api sends email only to users and teams of the
organization, and only imbi-api holds the Slack bot token. They send
the idempotency key ``<run_id>:<node_key>``: after a crash the engine
calls them again, and imbi-api returns the first result instead of
acting again, or ``409 outcome_unknown``.

An agent step asks imbi-api for the agent task of the step: imbi-api
makes it with the key ``<run_id>:<node_key>`` the first time, and
returns it after that. The step polls it until it is closed.

A run workflow step asks imbi-api for the child run of the step:
imbi-api starts it with the key ``<run_id>:<node_key>`` the first time,
and returns it after that. With ``wait``, the step reads the child
run's status from ``workflow_runtime`` until it is closed.

A run swarm step asks imbi-api for the swarm run of the step, the same
way, on each poll, until the run ends.

An HTTP request step asks imbi-api to send its request, with the key
``<run_id>:<node_key>:<attempt>``. imbi-api holds the secret of the
step and records each call with the key, so a repeat of an attempt
gets the first response and sends nothing, as for an LLM Call step.
A step whose method is not GET or HEAD retries an error only when its
node sets ``retries``: a new attempt can send the request again.

A script step runs its code in the sandbox of
:mod:`imbi.common.workflows.script_runner` (ADR 0027).

An LLM Call step asks imbi-api to run its saved prompt, with the key
``<run_id>:<node_key>:<attempt>``. imbi-api records each model call
with the key, so a repeat of an attempt (after a crash) gets the first
answer and makes no second call. A retry after a known failure is a
new attempt and a new call. A retry after a timeout sends the key of
the earlier attempt again: imbi-api returns the outcome of that call.
"""

import asyncio
import dataclasses
import datetime
import logging
import math
import re
import typing
import urllib.parse
import uuid

import httpx
import psycopg
import pydantic

from imbi.common import graph, models, versioning
from imbi.common.llm import resolve as llm_resolve
from imbi.common.llm import spend, typesafe
from imbi.common.plugins import base
from imbi.common.workflows import graph as wf
from imbi.common.workflows import registry, runtime, script_runner, step_type
from imbi.common.workflows.registry import (
    agent,
    assign_ticket,
    condition,
    create_ticket,
    deploy,
    email,
    get_ticket,
    http,
    llm_call,
    memory_edit,
    memory_read,
    model_decision,
    release,
    report_check,
    rollback,
    run_swarm,
    run_workflow,
    script,
    search_logs,
    slack,
    update_ticket,
    wait,
)
from imbi.workflows import settings, store

LOGGER = logging.getLogger(__name__)

#: Parameters can come from a trigger payload, so the values that name
#: a path or a ref are checked before a call, and every path segment is
#: quoted. A project and an environment are an id or a slug; a version
#: is a tag or a commit, with no ``/`` and no ``..``. A nanoid id can
#: start with ``_`` or ``-``.
_ID = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_REF = re.compile(r'^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$')

_DURATION = re.compile(rf'^{wait.DURATION}$')
_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}

#: The decision spend writes that run apart from their step. The set
#: keeps a reference to each task until it completes.
_spend_writes: set[asyncio.Task[None]] = set()


async def drain_spend_writes(limit: float | None = None) -> None:
    """Wait for the pending decision spend writes to complete.

    Shutdown calls this before it closes the database, so that a paid
    decision keeps its ledger row. ``limit`` is the maximum wait in
    seconds.
    """
    if _spend_writes:
        await asyncio.wait(set(_spend_writes), timeout=limit)


#: Statuses of a deployment run that end it, and the port they take.
_DEPLOYMENT_PORTS = {'success': 0, 'failure': 1, 'cancelled': 1}
#: The same for the status of a ``Deployment`` node.
_DEPLOYMENT_NODE_PORTS = {'success': 0, 'failed': 1, 'rolled_back': 1}

HTTP_OK = 200
HTTP_CLIENT_ERROR = 400
HTTP_FORBIDDEN = 403
HTTP_SERVER_ERROR = 500

#: Seconds that the engine waits for the answer of an LLM Call step.
#: More than the time after which imbi-api stops a call (its provider
#: timeout, 120 seconds, plus the render and a token), so imbi-api
#: always answers first.
LLM_CALL_TIMEOUT = 190.0
#: Seconds before the engine asks again for the answer of an LLM Call
#: step that imbi-api still runs.
LLM_CALL_POLL_SECONDS = 15
#: Seconds before the engine asks again for the answer of a plugin step
#: call that imbi-api still runs (ADR 0032).
PLUGIN_CALL_POLL_SECONDS = 15
#: The same for the request of an HTTP request step.
HTTP_CALL_POLL_SECONDS = 15
#: The 2xx statuses: an HTTP request step takes ``Succeeded``.
_HTTP_SUCCESS = range(200, 300)
#: The errors after which the request may have reached the host: a step
#: whose method can change something retries them only when the node
#: sets ``retries``.
_HTTP_MAYBE_SENT = frozenset({'http_timeout', 'http_transport_error'})
#: The errors after which the request did not reach imbi-api, so it is
#: safe to send it again for each step type.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


class StepError(Exception):
    """A step call failed. ``code`` is stored as the step's error.

    ``unreachable`` marks a call that did not connect to imbi-api, such
    as a connection refused while imbi-api restarts. The request was not
    sent, so the engine waits for imbi-api and sends it again.
    ``unknown`` marks a call that got no response after the request was
    possibly sent, such as a read timeout. A retry sends the same key.
    ``responded`` marks an error response from imbi-api, so an outage of
    imbi-api ended.
    """

    def __init__(  # noqa: PLR0913
        self,
        code: str,
        *,
        retry: bool,
        detail: typing.Any = None,
        unreachable: bool = False,
        unknown: bool = False,
        responded: bool = False,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retry = retry
        self.detail = detail
        self.unreachable = unreachable
        self.unknown = unknown
        self.responded = responded


@dataclasses.dataclass
class Call:
    """One call of a step."""

    organization_id: str
    workflow_slug: str
    run_id: uuid.UUID
    node: wf.Node
    #: The rendered parameters.
    params: dict[str, typing.Any]
    state: dict[str, typing.Any]
    #: ``<run_id>:<node_key>``; the same for every attempt.
    idempotency_key: str
    #: The attempt of the step: 1, then one more for each retry.
    attempt: int = 1
    #: Seconds before the engine cancels this call, or ``None``.
    time_limit: float | None = None
    #: The owner team of the workflow. A ``restricted`` model must allow
    #: it.
    owner_team_id: str | None = None


@dataclasses.dataclass
class Outcome:
    output: dict[str, typing.Any] | None = None
    port: int = 0
    #: The step reports a failure (a deployment failed). Not retried.
    failed: bool = False
    #: Call the step again at this time, with ``state``.
    resume_at: datetime.datetime | None = None
    state: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    #: The call got a response from imbi-api, so an outage of imbi-api
    #: ended (``StepError.responded`` is the same for an error). Set it after
    #: a response; a call that gets no response keeps the outage start.
    reached_api: bool = False


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class Api:
    """imbi-api as the ``imbi-workflows`` service account."""

    def __init__(
        self, client: httpx.AsyncClient, config: settings.Workflows
    ) -> None:
        self._client = client
        self._config = config
        self._token: str | None = None
        self._expires_at = _now()
        self._lock = asyncio.Lock()
        #: When imbi-api last sent a response, so a later connection
        #: error starts a new outage.
        self.answered_at: datetime.datetime | None = None

    async def bearer(self) -> str:
        async with self._lock:
            if self._token and _now() < self._expires_at:
                return self._token
            secret = self._config.sa_client_secret
            if not (self._config.sa_client_id and secret):
                raise StepError('service_account_not_configured', retry=False)
            response = await self._client.post(
                self._config.api_base_url + '/auth/token',
                data={
                    'grant_type': 'client_credentials',
                    'client_id': self._config.sa_client_id,
                    'client_secret': secret.get_secret_value(),
                },
            )
            self.answered_at = _now()
            if response.status_code != HTTP_OK:
                raise StepError(
                    f'token_http_{response.status_code}',
                    retry=response.status_code >= HTTP_SERVER_ERROR,
                    responded=True,
                )
            body = response.json()
            self._token = str(body['access_token'])
            # Refresh a minute early, so a call never starts with a token
            # about to lapse.
            self._expires_at = _now() + datetime.timedelta(
                seconds=int(body.get('expires_in', 900)) - 60
            )
            return self._token

    async def request(  # noqa: PLR0913
        self,
        method: str,
        path: str,
        *,
        json: dict[str, typing.Any] | None = None,
        headers: dict[str, str] | None = None,
        wait_seconds: float | None = None,
        token: str | None = None,
    ) -> dict[str, typing.Any]:
        """Call imbi-api and return the JSON body.

        ``wait_seconds`` replaces the timeout of the client for this
        call. ``token`` is sent instead of the cached one, so a caller
        that got it in its own time budget does not wait for a refresh.

        Raises:
            StepError: ``forbidden`` and other ``4xx`` responses are not
                retried; ``5xx`` responses and transport errors are. An
                error code in ``detail.error`` is retried when
                ``detail.retry`` is true.

        """
        try:
            response = await self._client.request(
                method,
                self._config.api_base_url + path,
                json=json,
                headers={
                    'Authorization': f'Bearer {token or await self.bearer()}',
                    **(headers or {}),
                },
                timeout=httpx.USE_CLIENT_DEFAULT
                if wait_seconds is None
                else wait_seconds,
            )
        except _NOT_SENT as e:
            raise StepError(
                type(e).__name__, retry=True, unreachable=True
            ) from e
        except httpx.TransportError as e:
            raise StepError(type(e).__name__, retry=True, unknown=True) from e
        except httpx.HTTPError as e:
            raise StepError(type(e).__name__, retry=True) from e
        self.answered_at = _now()
        if response.status_code >= HTTP_CLIENT_ERROR:
            try:
                body: typing.Any = response.json()
            except ValueError:
                # For example, an HTML 502 page of a proxy.
                body = None
            detail: typing.Any = (
                typing.cast('dict[str, typing.Any]', body).get('detail')
                if isinstance(body, dict)
                else None
            )
            if response.status_code == HTTP_FORBIDDEN:
                raise StepError(
                    'forbidden', retry=False, detail=detail, responded=True
                )
            if isinstance(detail, dict):
                found = typing.cast('dict[str, typing.Any]', detail)
                if found.get('error'):
                    raise StepError(
                        str(found['error']),
                        retry=found.get('retry') is True,
                        detail=detail,
                        responded=True,
                    )
            raise StepError(
                f'http_{response.status_code}',
                retry=response.status_code >= HTTP_SERVER_ERROR,
                detail=detail,
                responded=True,
            )
        if not response.content:  # 204
            return {}
        return typing.cast('dict[str, typing.Any]', response.json())


#: The driver of the decision models of a Model decision step.
_TYPESAFE = 'typesafe'

#: imbi-api records a release before its build; a failed build leaves
#: it with an open ``build-failure`` blocker and no tag on the remote.
_COMMIT_TAGS_QUERY: typing.LiteralString = """
MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release)
WHERE COALESCE(r.tag, '') <> ''
  AND (r.committish = {committish} OR r.promoted_committish = {committish})
OPTIONAL MATCH (r)-[:BLOCKED_BY]->(b:Blocker)
WHERE b.status = 'open' AND b.type = 'build-failure'
RETURN r.tag AS tag, r.committish = {committish} AS exact,
       count(b) AS failed
"""

_FAILED_BUILD_TAGS_QUERY: typing.LiteralString = """
MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release)
      -[:BLOCKED_BY]->(b:Blocker)
WHERE b.status = 'open' AND b.type = 'build-failure'
  AND COALESCE(r.tag, '') <> ''
RETURN DISTINCT r.tag AS tag
"""

_TAG_QUERY: typing.LiteralString = """
MATCH (:Project {{id: {project}}})-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})
RETURN r.id AS id
"""

_ORG_SLUG_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org}}}) RETURN o.slug AS slug
"""

_DEPLOYMENTS_QUERY: typing.LiteralString = """
MATCH (d:Deployment)-[:BELONGS_TO]->(:Project {{id: {project}}}),
      (d)-[:TARGETS]->(:Environment {{slug: {env}}})
        -[:BELONGS_TO]->(:Organization {{id: {org}}}),
      (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN r.tag AS tag, r.committish AS committish,
       r.promoted_committish AS promoted_committish, d.status AS status,
       coalesce(d.updated_at, d.created_at) AS at
"""


async def _values(
    db: graph.Graph,
    query: typing.LiteralString,
    params: dict[str, typing.Any],
    columns: list[str],
) -> list[dict[str, typing.Any]]:
    records = await db.execute(query, params, columns)
    return [{c: graph.parse_agtype(r[c]) for c in columns} for r in records]


class Executors:
    def __init__(
        self,
        api: Api,
        db: graph.Graph,
        config: settings.Workflows,
        runs: store.Store,
        scripts: script_runner.Runner | None = None,
    ) -> None:
        self.api = api
        self.db = db
        self.config = config
        self.scripts = scripts
        self.runs = runs

    async def run(self, call: Call) -> Outcome:  # noqa: C901, PLR0911, PLR0912
        match call.node.type:
            case 'wait':
                return self._wait(call)
            case 'condition':
                return self._condition(call)
            case 'model_decision':
                return await self._model_decision(call)
            case 'script':
                return await self._script(call)
            case 'email':
                return await self._email(call)
            case 'slack':
                return await self._slack(call)
            case 'deploy':
                return await self._deploy(call)
            case 'rollback':
                return await self._rollback(call)
            case 'release':
                return await self._release(call)
            case 'agent':
                return await self._agent(call)
            case (
                'assign_ticket'
                | 'get_ticket'
                | 'update_ticket'
                | 'create_ticket'
                | 'report_check'
            ):
                return await self._ticket(call)
            case 'run_workflow':
                return await self._run_workflow(call)
            case 'run_swarm':
                return await self._run_swarm(call)
            case 'llm_call':
                return await self._llm_call(call)
            case 'search_logs':
                return await self._search_logs(call)
            case 'memory_read' | 'memory_edit':
                return await self._memory(call)
            case 'http':
                return await self._http(call)
            case other:
                step = registry.get(other)
                if step is not None and step.plugin:
                    return await self._plugin_step(call, step)
                raise StepError(f'unknown_type:{other}', retry=False)

    def _wait(self, call: Call) -> Outcome:
        params = _params(wait.Params, call)
        match = _DURATION.match(params.duration)
        if match is None:
            # The rendered value is itself a reference.
            raise StepError('invalid_params', retry=False)
        try:
            seconds = int(match.group(1)) * _UNITS[match.group(2)]
            resume_at = _now() + datetime.timedelta(seconds=seconds)
        except (OverflowError, ValueError) as e:
            raise StepError('invalid_params', retry=False) from e
        until = call.state.get('until')
        if until is None:
            return Outcome(
                resume_at=resume_at, state={'until': resume_at.isoformat()}
            )
        if _now() < datetime.datetime.fromisoformat(until):
            return Outcome(
                resume_at=datetime.datetime.fromisoformat(until),
                state=call.state,
            )
        return Outcome(output={'waited_seconds': seconds})

    def _condition(self, call: Call) -> Outcome:
        params = _params(condition.Params, call)
        try:
            output = condition.evaluate(params)
        except condition.EvaluationError as error:
            raise StepError(error.code, retry=False) from error
        return Outcome(
            output=output.model_dump(), port=condition.port(params, output)
        )

    async def _model_decision(self, call: Call) -> Outcome:
        params = _params(model_decision.Params, call)
        try:
            resolved = await llm_resolve.resolve_model(
                self.db,
                [call.organization_id],
                model=params.model_id,
                team_id=call.owner_team_id,
                drivers=(_TYPESAFE,),
            )
            model = typing.cast('models.AIModel', resolved.model)
            api_key, base_url = llm_resolve.decision_endpoint(model)
        except llm_resolve.ModelUnusable as e:
            if e.reason == 'provider_credentials_unavailable':
                raise StepError(
                    'model_credentials_missing', retry=False
                ) from e
            raise StepError(
                'model_unavailable',
                retry=False,
                detail={'error': e.reason, 'message': e.message},
            ) from e
        try:
            result = await typesafe.decide(
                api_key,
                base_url,
                model.model_id,
                params.context or params.prompt,
                {
                    'decision': {
                        'type': 'choice',
                        'instructions': params.prompt,
                        'criteria': dict.fromkeys(params.branches),
                    }
                },
            )
        except typesafe.DecisionError as e:
            raise StepError(str(e), retry=True) from e
        # The write runs in its own task. If the step timeout expires
        # during the write, the paid decision is kept and the step does
        # not retry the decision call.
        task = asyncio.create_task(
            spend.record_decision(
                self.db, call.organization_id, model, result['usage']
            )
        )
        _spend_writes.add(task)
        task.add_done_callback(_spend_writes.discard)
        answer: dict[str, typing.Any] = result['answers'].get('decision', {})
        choice = answer.get('choice')
        if choice not in params.branches:
            raise StepError('model_answer_invalid', retry=True)
        probability = float(answer.get('probabilities', {}).get(choice, 0))
        port = (
            params.branches.index(choice)
            if probability >= params.min_confidence
            else len(params.branches) - 1
        )
        return Outcome(
            output={
                'choice': choice,
                'probability': probability,
                'reasoning': answer.get('reasoning'),
            },
            port=port,
        )

    async def _script(self, call: Call) -> Outcome:
        params = _params(script.Params, call)
        if self.scripts is None:
            raise StepError('script_runner_unavailable', retry=False)
        try:
            done = await self.scripts.run(
                params, max_seconds=call.node.timeout_seconds
            )
        except script_runner.Busy as e:
            raise StepError('script_busy', retry=True) from e
        except script_runner.ScriptError as e:
            raise StepError(str(e), retry=e.retry) from e
        return Outcome(output=done.output, port=done.port)

    async def _email(self, call: Call) -> Outcome:
        _params(email.Params, call)
        org = await self.org_slug(call.organization_id)
        sent = await self.api.request(
            'POST',
            _path(
                'organizations',
                org,
                'workflows',
                call.workflow_slug,
                'runs',
                call.run_id,
                'steps',
                call.node.id,
                'email',
            ),
            headers={'Idempotency-Key': call.idempotency_key},
        )
        failed: list[str] = sent.get('failed') or []
        if failed:
            # Not retried: imbi-api stored this result with the key, and
            # the other recipients already have the message.
            raise StepError('email_failed: ' + ', '.join(failed), retry=False)
        return Outcome(
            output={'recipients': sent['recipients']}, reached_api=True
        )

    async def _slack(self, call: Call) -> Outcome:
        params = _params(slack.Params, call)
        if call.node.params.get('thread_ts') and params.thread_ts is None:
            # The reference has no value. A reply must not become a new
            # message in the channel.
            raise StepError('invalid_params', retry=False)
        org = await self.org_slug(call.organization_id)
        try:
            posted = await self.api.request(
                'POST',
                _path(
                    'organizations',
                    org,
                    'workflows',
                    call.workflow_slug,
                    'runs',
                    call.run_id,
                    'steps',
                    call.node.id,
                    'slack',
                ),
                headers={'Idempotency-Key': call.idempotency_key},
            )
        except StepError as e:
            if e.code == 'slack_ratelimited':
                # Nothing posted, and imbi-api released the key.
                raise StepError(
                    e.code, retry=True, responded=e.responded
                ) from e
            if e.code != 'slack_unreachable':
                raise
            # Slack may have posted: fail the step so that an operator
            # can mark it done or run it again.
            raise StepError(
                'outcome_unknown', retry=False, responded=e.responded
            ) from e
        if posted.get('error') == slack.NO_SLACK_USER:
            return Outcome(
                output={'channel': '', 'ts': None, 'permalink': None},
                port=1,
                reached_api=True,
            )
        if posted.get('error'):
            # Not retried: imbi-api stored this result with the key.
            raise StepError(f'slack_failed: {posted["error"]}', retry=False)
        return Outcome(
            output={
                'channel': posted['channel'],
                'ts': posted.get('ts'),
                'permalink': posted.get('permalink'),
            },
            reached_api=True,
        )

    async def _ticket(self, call: Call) -> Outcome:
        match call.node.type:
            case 'get_ticket':
                return await self._get_ticket(call)
            case 'update_ticket':
                return await self._update_ticket(call)
            case 'create_ticket':
                return await self._create_ticket(call)
            case 'report_check':
                return await self._report_check(call)
            case _:
                return await self._assign_ticket(call)

    async def _report_check(self, call: Call) -> Outcome:
        params = _params(report_check.Params, call)
        result = await self._ticket_step(
            call,
            'report-check',
            # A replay returns the first event, so a retry writes one.
            headers={'Idempotency-Key': call.idempotency_key},
        )
        if result is None:
            raise StepError(f'ticket_not_found: {params.ticket}', retry=False)
        return Outcome(output=result, reached_api=True)

    async def _assign_ticket(self, call: Call) -> Outcome:
        _params(assign_ticket.Params, call)
        org = await self.org_slug(call.organization_id)
        result = await self.api.request(
            'POST',
            _path(
                'organizations',
                org,
                'workflows',
                call.workflow_slug,
                'runs',
                call.run_id,
                'steps',
                call.node.id,
                'assign-ticket',
            ),
            # A replay returns the first result, so it cannot undo a
            # later hand-off.
            headers={'Idempotency-Key': call.idempotency_key},
        )
        return Outcome(
            output=result,
            port=0 if result['assignee'] else 1,
            reached_api=True,
        )

    async def _ticket_step(
        self, call: Call, route: str, **kwargs: typing.Any
    ) -> dict[str, typing.Any] | None:
        """Call the route of a ticket step. ``None`` when the ticket is
        not found."""
        org = await self.org_slug(call.organization_id)
        try:
            return await self.api.request(
                'POST',
                _path(
                    'organizations',
                    org,
                    'workflows',
                    call.workflow_slug,
                    'runs',
                    call.run_id,
                    'steps',
                    call.node.id,
                    route,
                ),
                **kwargs,
            )
        except StepError as e:
            if e.code == 'ticket_not_found':
                return None
            raise

    async def _get_ticket(self, call: Call) -> Outcome:
        params = _params(get_ticket.Params, call)
        found = await self._ticket_step(call, 'get-ticket')
        if found is None:
            return Outcome(
                output={'task_id': params.ticket}, port=1, reached_api=True
            )
        return Outcome(output=found, reached_api=True)

    async def _update_ticket(self, call: Call) -> Outcome:
        params = _params(update_ticket.Params, call)
        result = await self._ticket_step(
            call,
            'update-ticket',
            # A replay returns the first result, so it cannot undo a
            # later change.
            headers={'Idempotency-Key': call.idempotency_key},
        )
        if result is None:
            return Outcome(
                output={'task_id': params.ticket}, port=2, reached_api=True
            )
        if result.get('error'):
            # Not retried: imbi-api stored this result with the key, and
            # the ticket has the changes before the refusal.
            raise StepError(str(result['error']), retry=False, detail=result)
        if result.get('stage_refused'):
            port = 3
        elif result.get('handed_off') is False:
            port = 1
        else:
            port = 0
        return Outcome(output=result, port=port, reached_api=True)

    async def _memory(self, call: Call) -> Outcome:
        """Read or edit memory. What imbi-api does not find, or refuses,
        takes the second port."""
        reads = call.node.type == 'memory_read'
        path = (
            _params(memory_read.Params, call).path
            if reads
            else _params(memory_edit.Params, call).path
        )
        try:
            # The read route ignores the key.
            result = await self._ticket_step(
                call,
                'memory-read' if reads else 'memory-edit',
                headers={'Idempotency-Key': call.idempotency_key},
            )
        except StepError as e:
            if e.code not in ('memory_not_found', 'memory_refused'):
                raise
            output: dict[str, typing.Any] = {'path': path}
            if isinstance(e.detail, dict) and not reads:
                detail = typing.cast('dict[str, typing.Any]', e.detail)
                output['message'] = detail.get('message')
            return Outcome(output=output, port=1, reached_api=True)
        return Outcome(output=result or {}, reached_api=True)

    async def _create_ticket(self, call: Call) -> Outcome:
        _params(create_ticket.Params, call)
        try:
            result = await self._ticket_step(call, 'create-ticket')
        except StepError as e:
            if e.code not in create_ticket.REFUSALS:
                raise
            # A refusal made no ticket, and a retry makes the same one.
            detail: dict[str, typing.Any] = (
                typing.cast('dict[str, typing.Any]', e.detail)
                if isinstance(e.detail, dict)
                else {}
            )
            message = detail.get('message')
            return Outcome(
                output={'error': e.code, 'message': message},
                port=1,
                reached_api=True,
            )
        return Outcome(output=result or {}, reached_api=True)

    async def _agent(self, call: Call) -> Outcome:
        params = _params(agent.Params, call)
        task = await self.api.request(
            'POST',
            await self._step_path(
                call.organization_id,
                call.workflow_slug,
                call.run_id,
                call.node.id,
                'agent-task',
            ),
        )
        if task['outcome'] is None:
            return Outcome(
                resume_at=self._agent_poll_at(),
                state={'task_id': task['task_id']},
                reached_api=True,
            )
        port = 0 if task['outcome'] in agent.SUCCEEDED else 1
        return Outcome(
            output={
                'task_id': task['task_id'],
                'outcome': task['outcome'],
                'reason': task['reason'],
                'summary': task['summary'],
                'result': _result(params, task.get('result'))
                if port == 0
                else None,
                # An imbi-api older than these fields leaves them out.
                **{
                    k: task.get(k) for k in agent.TicketAttributes.model_fields
                },
            },
            port=port,
            failed=port == 1,
            state={'task_id': task['task_id']},
            reached_api=True,
        )

    async def _run_workflow(self, call: Call) -> Outcome:
        params = _params(run_workflow.Params, call)
        if 'run_id' in call.state:
            return await self._child_run(call)
        child = await self.api.request(
            'POST',
            await self._step_path(
                call.organization_id,
                call.workflow_slug,
                call.run_id,
                call.node.id,
                'run-workflow',
            ),
        )
        state = {
            'workflow': str(child['workflow']),
            'run_id': str(child['run_id']),
        }
        if not params.wait:
            status = (
                run_workflow.SKIPPED
                if child['status'] == run_workflow.SKIPPED
                else 'queued'
            )
            return Outcome(
                output={**state, 'status': status},
                state=state,
                reached_api=True,
            )
        return dataclasses.replace(
            self._child_outcome(state, str(child['status'])), reached_api=True
        )

    async def _run_swarm(self, call: Call) -> Outcome:
        # imbi-api reads the target from the step: a pinned
        # ``{{ trigger.project }}`` renders to nothing here.
        run = await self.api.request(
            'POST',
            await self._step_path(
                call.organization_id,
                call.workflow_slug,
                call.run_id,
                call.node.id,
                'swarm-run',
            ),
        )
        state = {'run_id': str(run['run_id'])}
        if run['state'] not in run_swarm.ENDED:
            return Outcome(
                resume_at=self._agent_poll_at(),
                state=state,
                reached_api=True,
            )
        counts: dict[str, int] = run['counts']
        port = (
            0
            if run['state'] == run_swarm.FINISHED
            and not any(counts.get(s) for s in run_swarm.FAILED_STATES)
            else 1
        )
        return Outcome(
            output={
                'swarm': run['swarm'],
                'run_id': state['run_id'],
                'state': run['state'],
                **{s: counts.get(s, 0) for s in run_swarm.COUNTED},
            },
            port=port,
            failed=port == 1,
            state=state,
            reached_api=True,
        )

    async def _child_run(self, call: Call) -> Outcome:
        status = await self.runs.run_status(
            call.organization_id, uuid.UUID(call.state['run_id'])
        )
        if status is None:
            raise StepError('child_run_not_found', retry=False)
        return self._child_outcome(call.state, status)

    def _child_outcome(
        self, state: dict[str, typing.Any], status: str
    ) -> Outcome:
        """Finish the step when the child run is closed, else poll."""
        if status not in runtime.CLOSED:
            return Outcome(
                resume_at=_now()
                + datetime.timedelta(
                    seconds=self.config.run_workflow_poll_seconds
                ),
                state=state,
            )
        port = (
            0
            if status in (run_workflow.SUCCEEDED, run_workflow.SKIPPED)
            else 1
        )
        return Outcome(
            output={
                'workflow': state['workflow'],
                'run_id': state['run_id'],
                'status': status,
            },
            port=port,
            failed=port == 1,
            state=state,
        )

    async def _llm_call(self, call: Call) -> Outcome:
        params = _params(llm_call.Params, call)
        # Stop waiting before the engine cancels the call: a cancelled
        # call is a timeout, and its retry is a new attempt. The engine
        # limit includes the time to get the organization slug.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (call.time_limit or math.inf) * 0.9
        resume = Outcome(resume_at=_now(), state=call.state, reached_api=False)
        try:
            async with asyncio.timeout_at(
                deadline if math.isfinite(deadline) else None
            ):
                org = await self.org_slug(call.organization_id)
        except TimeoutError:
            return resume
        except psycopg.OperationalError:
            # The graph is not reachable. An error here would make the
            # engine retry with a new key while an earlier call of this
            # attempt can still run, so ask again later with this key.
            LOGGER.warning(
                'LLM Call %s: organization lookup failed; asking again',
                call.node.id,
                exc_info=True,
            )
            return Outcome(
                resume_at=_now()
                + datetime.timedelta(seconds=LLM_CALL_POLL_SECONDS),
                state=call.state,
                reached_api=False,
            )
        wait_seconds = min(LLM_CALL_TIMEOUT, deadline - loop.time())
        if wait_seconds <= 0:
            return resume
        # imbi-api still runs the call of this attempt, or the response
        # was lost and the outcome is unknown. Ask again with the same
        # key: a retry would be a new attempt and a second call.
        ask_again = Outcome(
            resume_at=_now()
            + datetime.timedelta(seconds=LLM_CALL_POLL_SECONDS),
            state=call.state,
        )
        try:
            # The httpx timeout applies to each phase of the request,
            # not to the total, so the total has its own limit.
            async with asyncio.timeout(wait_seconds):
                answer = await self.api.request(
                    'POST',
                    _path('organizations', org, 'prompts', 'run'),
                    json={
                        'ref': f'{params.prompt_ref}@{params.prompt_version}',
                        'variables': params.inputs,
                        'output_fields': [
                            f.model_dump(mode='json')
                            for f in params.output_fields
                        ],
                    },
                    headers={
                        'Idempotency-Key': (
                            f'{call.idempotency_key}:'
                            f'{call.state.get("key_attempt", call.attempt)}'
                        )
                    },
                    wait_seconds=wait_seconds,
                )
        except TimeoutError:
            return ask_again
        except StepError as e:
            if e.unreachable:
                # The request was not sent: the engine waits for imbi-api.
                raise
            # A 5xx with no error code, such as a failed record of the
            # answer, does not tell whether imbi-api made the call. A
            # failed token refresh while the call runs is the same.
            unknown = (
                e.retry and e.code.startswith(('http_', 'token_http_'))
            ) or isinstance(e.__cause__, httpx.HTTPError)
            if e.code != 'call_in_progress' and not unknown:
                raise
            # A transport error got no response: the outage start stays.
            return dataclasses.replace(
                ask_again,
                reached_api=not isinstance(e.__cause__, httpx.HTTPError),
            )
        if answer.get('n') != params.prompt_version:
            raise StepError('prompt_version_mismatch', retry=False)
        return Outcome(
            output=llm_call.Output.model_validate(
                {**answer, 'prompt_version': answer['n']}
            ).model_dump(mode='json'),
            reached_api=True,
        )

    async def _plugin_step(
        self, call: Call, step: step_type.StepType
    ) -> Outcome:
        """Ask imbi-api to run one call of a plugin step (ADR 0032).

        Each call has its own key ``<run_id>:<node_id>:<attempt>:<poll>``.
        A step that acts and cannot tell whether it acted sends the key
        of the attempt that timed out again, so imbi-api gives the
        outcome of that call instead of a second call.
        """
        # By alias: imbi-api validates the plugin model by alias.
        params = _params(step.params, call).model_dump(
            mode='json', by_alias=True
        )
        integration = str(params.pop('integration'))
        project_id = params.pop('project_id', None)
        _check('integration', integration, _ID)
        _check('project_id', project_id, _ID)
        org = await self.org_slug(call.organization_id)
        attempt = (
            call.state.get('key_attempt', call.attempt)
            if step.side_effect and not step.idempotent
            else call.attempt
        )
        poll = int(call.state.get('poll', 0))
        key = f'{call.run_id}:{call.node.id}:{attempt}:{poll}'
        # imbi-api also limits each call to its own maximum.
        limit = call.time_limit * 0.9 if call.time_limit else None
        try:
            found = await self.api.request(
                'POST',
                _path(
                    'organizations',
                    org,
                    'integrations',
                    integration,
                    'workflow-steps',
                    step.type,
                    'run',
                ),
                json={
                    'params': params,
                    'project_id': project_id,
                    'call': base.StepCall(
                        run_id=str(call.run_id),
                        workflow_slug=call.workflow_slug,
                        node_id=call.node.id,
                        attempt=call.attempt,
                        idempotency_key=key,
                        state=call.state.get('poll_state', {}),
                    ).model_dump(mode='json'),
                    'time_limit_seconds': limit,
                },
                headers={'Idempotency-Key': key},
            )
        except StepError as e:
            if e.code != 'call_in_progress':
                raise
            # imbi-api still runs the call with this key: ask again.
            return Outcome(
                resume_at=_now()
                + datetime.timedelta(seconds=PLUGIN_CALL_POLL_SECONDS),
                state=call.state,
                reached_api=True,
            )
        result = base.StepResult.model_validate(found)
        if result.poll:
            return Outcome(
                resume_at=_now()
                + datetime.timedelta(seconds=step.poll_seconds or 60),
                state={
                    **call.state,
                    'poll': poll + 1,
                    'poll_state': result.state,
                },
                reached_api=True,
            )
        ports = step.ports or ('',)
        if result.port not in ports:
            raise StepError('plugin_result_invalid', retry=False)
        return Outcome(
            output=result.output,
            port=ports.index(result.port),
            reached_api=True,
        )

    async def _http(self, call: Call) -> Outcome:
        """Ask imbi-api to send the request of an HTTP request step.

        After an error whose outcome is unknown, the key of that attempt
        goes again (``key_attempt``), so imbi-api gives its response.
        The engine limit includes the time to get the organization slug
        and the token, so the request's budget is what is left of it
        after that.
        """
        params = _params(http.Params, call)
        attempt = call.state.get('key_attempt', call.attempt)
        loop = asyncio.get_running_loop()
        started = loop.time()
        margin = (call.time_limit or 0) * 0.1
        resume = Outcome(resume_at=_now(), state=call.state, reached_api=False)
        try:
            async with asyncio.timeout(
                call.time_limit - margin if call.time_limit else None
            ):
                path = await self._step_path(
                    call.organization_id,
                    call.workflow_slug,
                    call.run_id,
                    call.node.id,
                    'http',
                )
                token = await self.api.bearer()
        except TimeoutError:
            return resume
        except _NOT_SENT as e:
            raise StepError(
                type(e).__name__, retry=True, unreachable=True
            ) from e
        except httpx.TransportError as e:
            raise StepError(type(e).__name__, retry=True, unknown=True) from e
        wait_seconds = (
            call.time_limit - (loop.time() - started)
            if call.time_limit
            else None
        )
        limit = None if wait_seconds is None else wait_seconds - margin
        if limit is not None and limit <= 0:
            return resume
        try:
            found = await self.api.request(
                'POST',
                path,
                json={
                    'attempt': call.attempt,
                    'method': params.method,
                    'url': params.url,
                    'headers': params.headers,
                    'query': params.query,
                    'body': params.body,
                    'project_id': params.project_id,
                    'time_limit_seconds': limit,
                },
                headers={
                    'Idempotency-Key': f'{call.idempotency_key}:{attempt}'
                },
                wait_seconds=wait_seconds,
                token=token,
            )
        except StepError as e:
            if e.code == 'call_in_progress':
                return Outcome(
                    resume_at=_now()
                    + datetime.timedelta(seconds=HTTP_CALL_POLL_SECONDS),
                    state=call.state,
                    reached_api=True,
                )
            if (
                e.code in _HTTP_MAYBE_SENT
                and params.method not in http.SAFE_METHODS
                and not call.node.retries
            ):
                raise StepError(
                    e.code,
                    retry=False,
                    detail=e.detail,
                    responded=e.responded,
                ) from e
            raise
        output = http.Output.model_validate(found)
        port = 0 if output.status in _HTTP_SUCCESS else 1
        if port == 0 and params.output_fields:
            output.result = _http_result(params, output.body_json)
        return Outcome(
            output=output.model_dump(mode='json', by_alias=True),
            port=port,
            failed=port == 1,
            reached_api=True,
        )

    async def _search_logs(self, call: Call) -> Outcome:
        params = _params(search_logs.Params, call)
        _check('project_id', params.project_id, _ID)
        query = {
            'source': params.source,
            'environment': params.environments,
            'start_time': params.start_time,
            'end_time': params.end_time,
            'cursor': params.cursor,
            'limit': params.limit,
            'filter': params.filters,
            'level': params.levels,
        }
        org = await self.org_slug(call.organization_id)
        found = await self.api.request(
            'GET',
            _path('organizations', org, 'projects', params.project_id, 'logs')
            + '/?'
            # An empty list sends nothing.
            + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None},
                doseq=True,
            ),
        )
        base.LogResult.model_validate(found)
        return Outcome(output=found, reached_api=True)

    async def cancel_agent_task(
        self,
        organization_id: str,
        slug: str,
        run_id: uuid.UUID,
        node_id: str,
    ) -> None:
        """Ask imbi-api to cancel the task of an agent step, if open."""
        await self._cancel_step(
            organization_id, slug, run_id, node_id, 'agent-task'
        )

    async def cancel_child_run(
        self,
        organization_id: str,
        slug: str,
        run_id: uuid.UUID,
        node_id: str,
    ) -> None:
        """Ask imbi-api to cancel the child run of a run workflow step,
        if open."""
        await self._cancel_step(
            organization_id, slug, run_id, node_id, 'run-workflow'
        )

    async def cancel_swarm_run(
        self,
        organization_id: str,
        slug: str,
        run_id: uuid.UUID,
        node_id: str,
    ) -> None:
        """Ask imbi-api to cancel the swarm run of a run swarm step,
        if open."""
        await self._cancel_step(
            organization_id, slug, run_id, node_id, 'swarm-run'
        )

    async def _cancel_step(
        self,
        organization_id: str,
        slug: str,
        run_id: uuid.UUID,
        node_id: str,
        route: str,
    ) -> None:
        await self.api.request(
            'POST',
            await self._step_path(
                organization_id, slug, run_id, node_id, route
            )
            + '/cancel',
        )

    async def _step_path(
        self,
        organization_id: str,
        slug: str,
        run_id: uuid.UUID,
        node_id: str,
        route: str,
    ) -> str:
        return _path(
            'organizations',
            await self.org_slug(organization_id),
            'workflows',
            slug,
            'runs',
            run_id,
            'steps',
            node_id,
            route,
        )

    async def notify_failure(
        self, organization_id: str, slug: str, run_id: uuid.UUID
    ) -> None:
        """Ask imbi-api to tell the owner team that a run failed."""
        org = await self.org_slug(organization_id)
        await self.api.request(
            'POST',
            _path(
                'organizations',
                org,
                'workflows',
                slug,
                'runs',
                run_id,
                'failure-notice',
            ),
            # A node key has no '/', so no step can make this key.
            headers={'Idempotency-Key': f'{run_id}/failure-notice'},
        )

    async def notify_ticket_failure(
        self, organization_id: str, slug: str, run_id: uuid.UUID
    ) -> None:
        """Ask imbi-api to comment on the ticket that started a run
        that failed or timed out."""
        org = await self.org_slug(organization_id)
        await self.api.request(
            'POST',
            _path(
                'organizations',
                org,
                'workflows',
                slug,
                'runs',
                run_id,
                'ticket-failure-notice',
            ),
            # A node key has no '/', so no step can make this key.
            headers={'Idempotency-Key': f'{run_id}/ticket-failure-notice'},
        )

    async def _deploy(self, call: Call) -> Outcome:
        params = _params(deploy.Params, call)
        return await self._deployment(
            call, params.project_id, params.environment, params.version
        )

    async def _rollback(self, call: Call) -> Outcome:
        params = _params(rollback.Params, call)
        _check('project_id', params.project_id, _ID)
        _check('environment', params.environment, _ID)
        version = call.state.get('version') or params.version
        if params.target != 'version' and 'run_id' not in call.state:
            version = await self._earlier_release(
                call.organization_id,
                params.project_id,
                params.environment,
                params.target,
                params.avoid_commit or '',
            )
        return await self._deployment(
            call,
            params.project_id,
            params.environment,
            typing.cast('str', version),
            action='redeploy',
        )

    async def _earlier_release(
        self,
        organization_id: str,
        project_id: str,
        environment: str,
        target: str,
        avoid_commit: str = '',
    ) -> str:
        """Return the release to roll back to.

        ``environment`` is a slug in the organization.
        ``last_healthy``: the newest release that succeeded, other than
        the release of the newest attempt. ``previous``: the release
        that succeeded before the one that serves now. Never a release of
        ``avoid_commit``.
        """
        found = await _values(
            self.db,
            _DEPLOYMENTS_QUERY,
            {
                'project': project_id,
                'env': environment,
                'org': organization_id,
            },
            ['tag', 'committish', 'promoted_committish', 'status', 'at'],
        )
        found.sort(key=lambda d: str(d['at']), reverse=True)
        releases = [str(d['tag'] or d['committish']) for d in found]
        succeeded = [d for d in found if d['status'] == 'success']
        labels = [str(d['tag'] or d['committish']) for d in succeeded]
        if target == 'last_healthy':
            avoid = releases[0] if releases else None
        else:
            avoid = labels[0] if labels else None
        for d, candidate in zip(succeeded, labels, strict=True):
            # shortcut: a tag that moved after its last heal still names
            # the old commit here; read the tag from GitHub if that bites.
            if candidate != avoid and not any(
                versioning.same_commit(str(d[k] or ''), avoid_commit)
                for k in ('committish', 'promoted_committish')
            ):
                return candidate
        raise StepError('no_release_to_roll_back_to', retry=False)

    async def _deployment(
        self,
        call: Call,
        project_id: str,
        environment: str,
        version: str,
        action: str = 'deploy',
    ) -> Outcome:
        _check('project_id', project_id, _ID)
        _check('environment', environment, _ID)
        _check('version', version, _REF)
        base = await self._deployments_path(call.organization_id, project_id)
        run_id = call.state.get('run_id')
        if run_id is None:
            commit = await self.api.request(
                'GET', base + _path('commits', version)
            )
            started = await self.api.request(
                'POST',
                base,
                json={
                    'action': action,
                    'environment': environment,
                    'committish': commit['sha'],
                    'ref_label': version,
                },
                headers={'Idempotency-Key': call.idempotency_key},
            )
            run: dict[str, typing.Any] = started['run']
        else:
            run = await self.api.request('GET', base + _path('runs', run_id))
        return self._run_outcome(run, {'version': version})

    def _run_outcome(
        self, run: dict[str, typing.Any], state: dict[str, typing.Any]
    ) -> Outcome:
        state = {**state, 'run_id': str(run['run_id'])}
        port = _DEPLOYMENT_PORTS.get(str(run.get('status')))
        if port is None:
            return Outcome(
                resume_at=self._poll_at(), state=state, reached_api=True
            )
        return Outcome(
            output={
                'deployment_id': str(run['run_id']),
                'status': str(run['status']),
            },
            port=port,
            failed=port == 1,
            reached_api=True,
        )

    async def _release(self, call: Call) -> Outcome:
        params = _params(release.Params, call)
        _check('project_id', params.project_id, _ID)
        _check('environment', params.environment or None, _ID)
        _check('from_environment', params.from_environment or None, _ID)
        _check('commit', params.commit, _REF)
        _check('tag', params.tag or None, _REF)
        base = await self._deployments_path(
            call.organization_id, params.project_id
        )
        if 'tag' not in call.state:
            try:
                chosen = await self._choose(call, params, base)
            except _Refused as e:
                return _refused(e.reason)
            # Kept before the promote: a retry sends the same release.
            return Outcome(resume_at=_now(), state=chosen, reached_api=True)
        state = {k: call.state[k] for k in ('tag', 'notes', 'degraded', 'sha')}
        if 'artifact_run_id' in call.state:
            return await self._promote_status(
                call, params, state, str(call.state['artifact_run_id'])
            )
        if not params.environment:
            return await self._cut(call, base, state)
        run_id = call.state.get('run_id')
        if run_id is None:
            return await self._promote(call, params, base, state)
        run = await self.api.request('GET', base + _path('runs', run_id))
        return _with_tag(self._run_outcome(run, state), state)

    async def _cut(
        self, call: Call, base: str, state: dict[str, typing.Any]
    ) -> Outcome:
        """Cut the release with no deployment. A retry cuts the same tag:
        imbi-api accepts a tag that the first call cut."""
        try:
            cut = await self._refusable(
                'POST',
                base + _path('releases', 'cut'),
                json={
                    'committish': state['sha'],
                    'tag': state['tag'],
                    'release_notes_markdown': state['notes'],
                },
                headers={'Idempotency-Key': call.idempotency_key},
            )
        except _Refused as e:
            return _tagged(state, '', 'refused', e.reason)
        if cut.get('phase') != 'building':
            return _tagged(state, '', 'success')
        return self._building(state, cut)

    async def _promote(
        self,
        call: Call,
        params: release.Params,
        base: str,
        state: dict[str, typing.Any],
    ) -> Outcome:
        try:
            started = await self._refusable(
                'POST',
                base,
                json={
                    'action': 'promote',
                    'from_environment': params.from_environment,
                    'to_environment': params.environment,
                    'from_committish': state['sha'],
                    'tag': state['tag'],
                    'release_notes_markdown': state['notes'],
                },
                headers={'Idempotency-Key': call.idempotency_key},
            )
        except _Refused as e:
            return _tagged(state, '', 'refused', e.reason)
        if started.get('phase') != 'building':
            run: dict[str, typing.Any] = started['run']
            if started.get('recorded') is False or not run.get('run_id'):
                # imbi-api answers 202 when the deployment did not start,
                # and says why in warning.
                return _tagged(
                    state,
                    '',
                    str(run.get('status')),
                    started.get('warning') or 'deployment_not_reported',
                )
            return _with_tag(self._run_outcome(run, state), state)
        return self._building(state, started)

    def _building(
        self, state: dict[str, typing.Any], started: dict[str, typing.Any]
    ) -> Outcome:
        # A Release workflow builds first; promote-status reports the rest.
        artifact = str(started.get('artifact_run_id') or '')
        if started.get('watched') is False:
            # Nothing would move promote-status past building.
            return _tagged(state, artifact, 'building', 'promote_not_watched')
        return Outcome(
            resume_at=self._poll_at(),
            state={**state, 'artifact_run_id': artifact},
            reached_api=True,
        )

    async def _promote_status(
        self,
        call: Call,
        params: release.Params,
        state: dict[str, typing.Any],
        artifact: str,
    ) -> Outcome:
        base = await self._deployments_path(
            call.organization_id, params.project_id
        )
        path = base + _path('promote-status')
        if not params.environment:
            # A release has no deployment for the fallback to find, so it
            # reads the record of its own tag, which no other promote
            # writes over.
            path += '?' + urllib.parse.urlencode({'tag': state['tag']})
        found = await self.api.request('GET', path)
        ours = (
            found.get('artifact_run_id') == artifact
            if artifact
            else (found.get('tag'), found.get('environment'))
            == (state['tag'], params.environment)
        )
        if not ours:
            # One record per project, rewritten by each promote in flight.
            return await self._tag_deployment(call, params, state, artifact)
        status = str(found.get('status'))
        if status in ('building', 'deploying'):
            return Outcome(
                resume_at=self._poll_at(),
                state={**state, 'artifact_run_id': artifact},
                reached_api=True,
            )
        ran = found.get('deployment_run_id')
        if status == 'success':
            return _tagged(state, artifact, status, deployment_run_id=ran)
        error = found.get('error')
        return _tagged(
            state,
            artifact,
            status,
            f'{status}: {error}' if error else status,
            deployment_run_id=ran,
        )

    async def _tag_deployment(
        self,
        call: Call,
        params: release.Params,
        state: dict[str, typing.Any],
        artifact: str,
    ) -> Outcome:
        # The step cut the tag, so every deployment of it is this one.
        deployed = [
            d
            for d in await self._deployments(call, params)
            if d['tag'] == state['tag']
        ]
        status = str(deployed[0]['status']) if deployed else ''
        port = _DEPLOYMENT_NODE_PORTS.get(status)
        if port is not None:
            return _tagged(
                state,
                artifact,
                status,
                f'deployment_{status}' if port else None,
            )
        if state['tag'] in await self._failed_build_tags(params):
            return _tagged(state, artifact, 'build_failed', 'build_failed')
        return Outcome(
            resume_at=self._poll_at(),
            state={**state, 'artifact_run_id': artifact},
            reached_api=True,
        )

    def _agent_poll_at(self) -> datetime.datetime:
        return _now() + datetime.timedelta(
            seconds=self.config.agent_poll_seconds
        )

    def _poll_at(self) -> datetime.datetime:
        return _now() + datetime.timedelta(
            seconds=self.config.deploy_poll_seconds
        )

    async def _choose(
        self, call: Call, params: release.Params, base: str
    ) -> dict[str, typing.Any]:
        commit = await self._refusable(
            'GET', base + _path('commits', params.commit)
        )
        sha = str(commit['sha'])
        existing = await self._commit_tag(params.project_id, sha)
        if existing:
            # A deploy step deploys an existing tag.
            raise _Refused(f'commit_already_tagged: {existing}')
        tag, notes = params.tag, params.release_notes
        draft: dict[str, typing.Any] = {}
        if not (tag and notes):
            draft = await self._draft(call, params, base, sha)
        tag = tag or str(draft['version'])
        _check('tag', tag, _REF)
        if await _values(
            self.db,
            _TAG_QUERY,
            {'project': params.project_id, 'tag': tag},
            ['id'],
        ):
            # Cutting it again would ship the code of the existing tag.
            raise _Refused(f'tag_exists: {tag}')
        return {
            'tag': tag,
            'notes': notes or str(draft.get('notes_markdown') or ''),
            'degraded': draft.get('degraded') is True,
            'sha': sha,
        }

    async def _draft(
        self, call: Call, params: release.Params, base: str, sha: str
    ) -> dict[str, typing.Any]:
        drift = await self._refusable('GET', base + _path('release-drift'))
        running = [
            d
            for d in await self._deployments(call, params)
            if d['status'] == 'success'
        ]
        # As the promote card: from the newest tag, or the deployed one, or
        # the history when there is none; the version also bumps past failed
        # builds, whose tags are taken but never reached the remote.
        bump_from = drift.get('latest_tag') or (
            running[0]['tag'] if running else None
        )
        return await self._refusable(
            'POST',
            base + _path('draft-release-notes'),
            json={
                'base_sha': bump_from or '',
                'head_sha': sha,
                'last_tag': _newest(
                    bump_from, *await self._failed_build_tags(params)
                ),
            },
        )

    async def _deployments(
        self, call: Call, params: release.Params
    ) -> list[dict[str, typing.Any]]:
        if not params.environment:
            return []  # A release with no environment has no deployments.
        found = await _values(
            self.db,
            _DEPLOYMENTS_QUERY,
            {
                'project': params.project_id,
                'env': params.environment,
                'org': call.organization_id,
            },
            ['tag', 'committish', 'promoted_committish', 'status', 'at'],
        )
        return sorted(found, key=lambda d: str(d['at']), reverse=True)

    async def _failed_build_tags(self, params: release.Params) -> list[str]:
        found = await _values(
            self.db,
            _FAILED_BUILD_TAGS_QUERY,
            {'project': params.project_id},
            ['tag'],
        )
        return [str(f['tag']) for f in found]

    async def _commit_tag(self, project_id: str, sha: str) -> str | None:
        found = await _values(
            self.db,
            _COMMIT_TAGS_QUERY,
            {
                'project': project_id,
                'committish': versioning.short_committish(sha),
            },
            ['tag', 'exact', 'failed'],
        )
        found = [f for f in found if not f['failed']]
        exact = {str(f['tag']) for f in found if f['exact'] is True}
        tags = sorted(exact or {str(f['tag']) for f in found})
        if len(tags) > 1:
            raise _Refused(f'commit_has_several_tags: {", ".join(tags)}')
        return tags[0] if tags else None

    async def _refusable(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, typing.Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, typing.Any]:
        try:
            return await self.api.request(
                method, path, json=json, headers=headers
            )
        except StepError as e:
            reason = _refusal(e)
            if reason is None:
                raise
            raise _Refused(reason) from e

    async def _deployments_path(
        self, organization_id: str, project_id: str
    ) -> str:
        org = await self.org_slug(organization_id)
        return _path(
            'organizations', org, 'projects', project_id, 'deployments'
        )

    async def org_slug(self, organization_id: str) -> str:
        found = await _values(
            self.db, _ORG_SLUG_QUERY, {'org': organization_id}, ['slug']
        )
        if not found:
            raise StepError('organization_not_found', retry=False)
        return str(found[0]['slug'])


def _tagged(
    state: dict[str, typing.Any],
    deployment_id: str,
    status: str,
    error: str | None = None,
    *,
    deployment_run_id: str | None = None,
) -> Outcome:
    return Outcome(
        output=release.Output(
            deployment_id=deployment_id,
            deployment_run_id=deployment_run_id,
            status=status,
            tag=state['tag'],
            release_notes=state['notes'],
            degraded=state['degraded'],
            error=error,
        ).model_dump(mode='json'),
        port=0 if error is None else 1,
        failed=error is not None,
        reached_api=True,
    )


def _with_tag(outcome: Outcome, state: dict[str, typing.Any]) -> Outcome:
    if outcome.output is None:
        return outcome
    status = str(outcome.output['status'])
    # Without a Release workflow, the run is the deployment.
    run_id = str(outcome.output['deployment_id'])
    return _tagged(
        state,
        run_id,
        status,
        f'deployment_{status}' if outcome.failed else None,
        deployment_run_id=run_id or None,
    )


def _newest(*tags: typing.Any) -> str | None:
    named = [str(t) for t in tags if t]
    ranked = [
        (key, t)
        for t in named
        if (key := versioning.release_version_key(t)) is not None
    ]
    if ranked:
        return max(ranked)[1]
    return named[0] if named else None


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_REFUSALS = frozenset({'http_400', 'http_404', 'http_409'})


def _refusal(error: StepError) -> str | None:
    """Return why imbi-api refused a promote, or ``None``.

    imbi-api gives the reason as text (an open blocker, a failing CI, an
    environment it cannot promote to), or as the code of a ``403``. A
    detail with an error code, such as ``outcome_unknown``, is not one.
    """
    detail = error.detail
    if error.code in _REFUSALS and isinstance(detail, str):
        return detail
    if error.code == 'forbidden' and isinstance(detail, dict):
        found = typing.cast('dict[str, typing.Any]', detail)
        if found.get('error'):
            message = found.get('message')
            code = str(found['error'])
            return f'{code}: {message}' if message else code
    return None


def _refused(error: str) -> Outcome:
    return _tagged(
        {'tag': None, 'notes': '', 'degraded': False}, '', 'refused', error
    )


def _check(name: str, value: str | None, pattern: re.Pattern[str]) -> None:
    """Refuse a value that is not safe in a URL or a ref. Not retried."""
    if value is not None and not pattern.fullmatch(value):
        raise StepError(f'invalid_{name}', retry=False)


def _path(*segments: object) -> str:
    """Return ``/a/b/c`` with every segment quoted."""
    return ''.join('/' + urllib.parse.quote(str(s), safe='') for s in segments)


def _result(
    params: agent.Params, result: dict[str, typing.Any] | None
) -> dict[str, typing.Any] | None:
    """Return the structured output with every field of the step."""
    if result is None:
        return None
    return agent.complete_result(params.output_fields, result)


def _http_result(
    params: http.Params, body: pydantic.JsonValue
) -> dict[str, typing.Any]:
    """Return the ``output_fields`` of the JSON response as the
    structured output of the step. Other properties are left out.

    Raises:
        StepError: ``http_result_invalid``: the response is not a JSON
            object with the ``output_fields`` of the step.

    """
    if not isinstance(body, dict):
        raise StepError(
            'http_result_invalid',
            retry=False,
            detail='the response is not a JSON object',
        )
    picked = _pick(params.output_fields, body)
    error = script_runner.schema_error(params.output_fields, picked)
    if error is not None:
        raise StepError('http_result_invalid', retry=False, detail=error)
    return agent.complete_result(params.output_fields, picked)


def _pick(
    fields: list[agent.OutputField], value: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Return the properties of ``value`` that ``fields`` name, and of
    each object in them the properties that its fields name."""
    picked: dict[str, typing.Any] = {}
    for field in fields:
        if field.name not in value:
            continue
        item = value[field.name]
        if field.fields:
            names = {each.name for each in field.fields}
            item = _pick_names(names, item)
        picked[field.name] = item
    return picked


def _pick_names(names: set[str], value: typing.Any) -> typing.Any:
    if isinstance(value, dict):
        found = typing.cast('dict[str, typing.Any]', value)
        return {k: v for k, v in found.items() if k in names}
    if isinstance(value, list):
        return [
            _pick_names(names, each)
            for each in typing.cast('list[typing.Any]', value)  # type: ignore[redundant-cast]
        ]
    return value


def _params[T: pydantic.BaseModel](model: type[T], call: Call) -> T:
    try:
        return model.model_validate(call.params)
    except pydantic.ValidationError as e:
        raise StepError('invalid_params', retry=False) from e
