"""The resolution service of the secrets broker (ADR 0022, plan 9.4/9.5).

These are functions for trusted callers, not routes. The caller gives a
:class:`ResolutionContext` that it took from the agent token and the
chain pin (organization, agent, project, task, runner); a request can
never set them. The harness routes (:mod:`imbi.api.endpoints.harness`)
call this service.

Rules that this module keeps:

- Access is denied unless exactly one enabled grant allows the whole
  request. Missing context is a denial.
- A handle has 256 random bits and is stored only as an HMAC, with a key
  derived from ``IMBI_AUTH_JWT_SECRET`` and a label of its own.
- Materialization checks the provider, binding, and grant again, and
  consumes the handle and the nonce in one transaction, so one handle
  gives material at most ``materialization_limit`` times.
- Release and provider revocation are separate results. A failed
  revocation stays ``failed`` and the sweep tries it again.
- Material is held only in :class:`~.providers.Material` and
  :class:`Materialization`; neither has a readable ``repr``.
- Each audit event commits with its operation, in the outbox
  (:mod:`.audit`). A create, a materialization, and a release also
  write a :data:`TASK_EVENT_TYPE` event on the task (ADR 0020), with
  the reference, the purpose, and the result. A model key step writes
  one only when it is denied or fails. No event holds material or a
  handle.
"""

import asyncio
import base64
import contextlib
import dataclasses
import datetime
import hashlib
import hmac
import logging
import re
import secrets
import typing
import uuid
from collections import abc

import orjson
import psycopg
import psycopg.errors
import psycopg_pool
from psycopg import rows

from imbi.api.secret_broker import audit, model_key, providers
from imbi.api.swarms import service as swarm_service
from imbi.api.tickets import log
from imbi.api.tickets import store as task_store
from imbi.common import settings
from imbi.common.auth import encryption
from imbi.common.plugins import identity as plugin_identity
from imbi.common.plugins.secrets import Reference as Reference
from imbi.common.plugins.secrets import (
    parse_reference as parse_reference,
)

LOGGER = logging.getLogger(__name__)

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Conn = psycopg.AsyncConnection[typing.Any]
type Row = dict[str, typing.Any]

DeliveryMode = typing.Literal[
    'file_descriptor', 'stdin', 'file', 'environment', 'http_header'
]
DELIVERY_MODES: tuple[DeliveryMode, ...] = typing.get_args(DeliveryMode)
#: The delivery of the secret of a workflow HTTP request step: imbi-api
#: puts it in one header of a request to a host that the binding lists.
#: Never the delivery of a task resolution.
HTTP_HEADER: DeliveryMode = 'http_header'

#: The upper limit of any resolution lifetime, in seconds.
MAX_TTL_SECONDS = 3600
#: The runner's own setup secrets (ADR 0022, H22). The executor gets
#: them on a file descriptor and never gives them to a model command.
SETUP_PURPOSES = frozenset(
    {
        'marketplace_fetch',
        'mcp_header',
        'model_inference',
        # The GitHub tokens of the broker of a swarm task (ADR 0029).
        'swarm_admin',
        'swarm_read',
        'swarm_write',
        'workspace_checkout',
    }
)
#: The purposes of the broker of a swarm task: only for a task of a
#: swarm run (:attr:`ResolutionContext.swarm_task_kind`).
SWARM_PURPOSES = frozenset({'swarm_admin', 'swarm_read', 'swarm_write'})
#: The purpose of the credential of an MCP server of the assistant and
#: the Slack bot (:meth:`Broker.mcp_credential`). No grant uses it.
MCP_PURPOSE = 'assistant_mcp'
#: Purposes that nothing uses any more. Their stored grants were for the
#: runner only, so the broker refuses them instead of letting them become
#: ordinary purposes that a model command can request.
RETIRED_PURPOSES = frozenset({'mcp_server'})

#: Seconds after which an unfinished materialization counts as crashed
#: and no longer keeps a runner fenced.
MATERIALIZE_TIMEOUT = 300
#: Seconds that the revocation of the lease of a workflow HTTP request
#: step's secret may take, so that it cannot hold back the response.
REVOKE_TIMEOUT = 10

#: Response headers of a materialization (plan 9.1, rule 13). The route
#: also turns off body capture.
NO_STORE_HEADERS: dict[str, str] = {
    'Cache-Control': 'no-store',
    'Pragma': 'no-cache',
    'X-Content-Type-Options': 'nosniff',
}

#: The ADR 0020 task event of a resolution step.
TASK_EVENT_TYPE = 'secret.resolution'
#: The audit event types that also write a task event, and its action.
_TASK_ACTIONS: dict[str, str] = {
    'secret_resolution_allowed': 'created',
    'secret_resolution_denied': 'created',
    'secret_materialized': 'materialized',
    'secret_resolution_released': 'released',
}

_HANDLE_LABEL = b'imbi-secret-handle-v1'
_NONCE_LABEL = b'imbi-secret-nonce-v1'
_HANDLE_PREFIX = 'imh_'

PURPOSE = re.compile(r'[a-z][a-z0-9_]{0,63}')
_ENV_NAME = re.compile(r'[A-Z][A-Z0-9_]{0,127}')
_FILE_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
#: A lower case host name: an ``http_header`` target and an entry of
#: ``allowed_hosts``.
HOST_NAME = re.compile(
    r'(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
    r'(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*'
)
#: Environment names that change how a process loads, runs, trusts TLS,
#: or routes its traffic. A name is refused when it is in this set,
#: starts with a prefix, or ends with a suffix below.
_UNSAFE_ENV = frozenset(
    {
        'BASH_ENV',
        'CURL_CA_BUNDLE',
        'EDITOR',
        'ENV',
        'HOME',
        'IFS',
        'PAGER',
        'PATH',
        'PERL5LIB',
        'PERL5OPT',
        'PROMPT_COMMAND',
        'PS4',
        'REQUESTS_CA_BUNDLE',
        'RUBYLIB',
        'RUBYOPT',
        'SHELL',
        'SHELLOPTS',
        'VISUAL',
    }
)
_UNSAFE_ENV_PREFIXES = (
    'BASH_FUNC_',
    'DYLD_',
    'GCONV_',
    'GIT_',
    'JAVA_',
    'JDK_',
    'LD_',
    'NODE_',
    'PYTHON',
    'SSH_',
    'SSL_CERT_',
)
_UNSAFE_ENV_SUFFIXES = ('_PROXY',)


# --- References and request syntax ---------------------------------------


def check_delivery(mode: str, target: str | None) -> str | None:
    """Return the delivery target when it is safe for its mode.

    - ``environment``: an upper case name that does not change how a
      process loads or runs (``PATH``, ``LD_*``, ...)
    - ``file``: a plain file name; the executor puts it in a private
      directory
    - ``file_descriptor``: a descriptor number from 3 to 255
    - ``stdin``: no target
    - ``http_header``: a lower case host name

    Raises:
        BrokerError: ``delivery_mode_not_allowed``.

    """
    ok = False
    if mode == 'environment':
        ok = target is not None and _safe_env_name(target)
    elif mode == 'file':
        ok = target is not None and _FILE_NAME.fullmatch(target) is not None
    elif mode == 'file_descriptor':
        ok = target is not None and target.isascii() and target.isdigit()
        ok = ok and 3 <= int(typing.cast(str, target)) <= 255
    elif mode == 'stdin':
        ok = not target
        target = None
    elif mode == HTTP_HEADER:
        ok = target is not None and HOST_NAME.fullmatch(target) is not None
    if not ok:
        raise providers.BrokerError(
            'delivery_mode_not_allowed', 'invalid_target'
        )
    return target


def env_members(
    material: providers.Material, binding: Row, row: Row
) -> dict[str, str]:
    """Return the JSON members that go into their own environment names.

    Only for ``environment`` delivery without a ``#field``: each string
    member with a safe name (as :func:`check_delivery`). A binding with
    a target list allows only those names. The requested target is
    set already (:func:`select_target_member`), so a member with its
    name is left out.
    """
    if row['field'] is not None or row['delivery_mode'] != 'environment':
        return {}
    document = _json_object(material)
    if document is None:
        return {}
    targets: list[str] = binding['allowed_delivery_targets']
    return {
        name: value
        for name, value in document.items()
        if isinstance(value, str)
        and name != row['delivery_target']
        and _safe_env_name(name)
        and (not targets or name in targets)
    }


def select_target_member(material: providers.Material, row: Row) -> None:
    """For ``environment`` delivery without a ``#field``, give the
    requested target the string member with its name in place of the
    whole JSON object. A model that sets ``env`` to a member's name
    and leaves off the ``#field`` wants that member."""
    if row['field'] is not None or row['delivery_mode'] != 'environment':
        return
    document = _json_object(material)
    value = None if document is None else document.get(row['delivery_target'])
    if isinstance(value, str):
        material.value = value.encode()


def _json_object(material: providers.Material) -> dict[str, typing.Any] | None:
    """The material as a JSON object, if it is one."""
    try:
        document = orjson.loads(material.value)
    except orjson.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    return typing.cast(dict[str, typing.Any], document)


def _safe_env_name(name: str) -> bool:
    return (
        _ENV_NAME.fullmatch(name) is not None
        and name not in _UNSAFE_ENV
        and not name.startswith(_UNSAFE_ENV_PREFIXES)
        and not name.endswith(_UNSAFE_ENV_SUFFIXES)
    )


def _digest(label: bytes, value: str) -> bytes:
    """Return the keyed hash of a handle or a nonce.

    The key is derived from ``IMBI_AUTH_JWT_SECRET`` with a label of its
    own, as other service secrets are, so it changes when that secret
    rotates (every open handle then stops working).
    """
    key = hmac.new(
        settings.get_auth_settings().jwt_secret.encode(),
        label,
        hashlib.sha256,
    ).digest()
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


# --- Service types --------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ResolutionContext:
    """Who asks, from trusted state only (the token and the chain pin)."""

    organization_id: str
    agent_id: str
    #: The projects of the task, in any order.
    project_ids: tuple[str, ...]
    task_id: uuid.UUID
    runner_id: str
    #: The ``task_kind`` of a task of a swarm run (``swarm_planner`` or
    #: ``swarm``); ``None`` for each other task.
    swarm_task_kind: str | None = None


@dataclasses.dataclass(frozen=True)
class WorkflowContext:
    """The HTTP request step that asks, from the run that imbi-api
    loaded: never from the request of the engine."""

    organization_id: str
    workflow_id: str
    run_id: uuid.UUID
    node_key: str
    #: The project of the step, or none.
    project_ids: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class HeaderSecret:
    """The value of an HTTP request step's secret, and how long it
    lives."""

    value: bytes = dataclasses.field(repr=False)
    ttl_seconds: int


@dataclasses.dataclass(frozen=True)
class ResolutionRequest:
    """What the runner asks for."""

    reference: str
    purpose: str
    ttl_seconds: int
    delivery_mode: str
    delivery_target: str | None = None
    idempotency_key: str | None = None
    #: The ``owner/name`` repository a ``marketplace_fetch`` token is for,
    #: or, for the swarm planner, a repository of the installation owner.
    repository: str | None = None


@dataclasses.dataclass(frozen=True)
class Created:
    """A new resolution. ``handle`` goes to the executor only."""

    resolution_id: uuid.UUID
    handle: str = dataclasses.field(repr=False)
    state: str
    expires_at: datetime.datetime
    delivery_mode: str
    delivery_target: str | None


@dataclasses.dataclass(frozen=True)
class ExecutorContext:
    """The runner that the executor credential belongs to."""

    runner_id: str


@dataclasses.dataclass(frozen=True)
class MaterializeRequest:
    """What the executor sends. The context must equal the resolution."""

    handle: str = dataclasses.field(repr=False)
    nonce: str = dataclasses.field(repr=False)
    task_id: uuid.UUID
    agent_id: str
    purpose: str


class Materialization:
    """Material for one child process. No readable ``repr``, no pickle."""

    __slots__ = (
        'bearer',
        'credential_expires_at',
        'delivery_mode',
        'delivery_target',
        'encoding',
        'material',
        'members',
        'resolution_expires_at',
        'resolution_id',
    )

    def __init__(
        self,
        row: Row,
        material: providers.Material,
        members: dict[str, str],
    ) -> None:
        self.resolution_id: uuid.UUID = row['id']
        #: The JSON members that go into their own environment names
        #: (:func:`env_members`).
        self.members = members
        self.delivery_mode: str = row['delivery_mode']
        self.delivery_target: str | None = row['delivery_target']
        self.resolution_expires_at: datetime.datetime = row['expires_at']
        self.credential_expires_at = material.credential_expires_at
        self.bearer = material.bearer
        self.encoding, self.material = _encode(material)

    def __repr__(self) -> str:
        return f'<Materialization {self.resolution_id} redacted>'

    __str__ = __repr__

    def __reduce__(self) -> typing.NoReturn:
        raise TypeError('Materialization cannot be serialized')

    def body(self) -> dict[str, typing.Any]:
        """The response body. Send it with :data:`NO_STORE_HEADERS`."""
        return {
            'resolution_id': str(self.resolution_id),
            'encoding': self.encoding,
            'material': self.material,
            'members': self.members,
            'delivery': {
                'mode': self.delivery_mode,
                'target': self.delivery_target,
            },
            'resolution_expires_at': self.resolution_expires_at.isoformat(),
            'bearer': self.bearer,
            'credential_expires_at': (
                self.credential_expires_at.isoformat()
                if self.credential_expires_at
                else None
            ),
        }


def _encode(material: providers.Material) -> tuple[str, str]:
    if not material.binary:
        try:
            return 'utf8', material.value.decode('utf-8')
        except UnicodeDecodeError:
            pass
    return 'base64', base64.b64encode(material.value).decode('ascii')


@dataclasses.dataclass(frozen=True)
class Decision:
    """The binding, provider, and the one grant that allow a request."""

    binding: Row
    provider: Row
    grant: Row
    #: Set only for :data:`model_key.REFERENCE`: the AI provider of the
    #: task, with no binding, provider, or grant row.
    ai_provider_id: str | None = None


# --- Policy ---------------------------------------------------------------

#: The enabled grants of an organization that allow a binding for an
#: agent, the projects of a task, a purpose, and a delivery mode. A
#: grant with no project ids allows any project when ``%(org_wide)s``.
#: A grant with project ids must list all the projects of the task; a
#: task with no project matches only a grant with no project ids.
#: The grant ``g`` allows the task projects ``%(projects)s``.
PROJECTS_ALLOWED = (
    '((cardinality(g.project_ids) = 0 AND %(org_wide)s)'
    ' OR (cardinality(%(projects)s::TEXT[]) > 0'
    ' AND %(projects)s::TEXT[] <@ g.project_ids))'
)


def org_wide_allowed(origin_kind: str | None) -> bool:
    """Whether a grant with no project ids applies to a ticket of
    ``origin_kind``. An analysis ticket of the PM agent skips the process
    of its initiative, so it does not (#1620)."""
    return origin_kind != task_store.PM_ANALYSIS_ORIGIN


#: The subject is an agent or a workflow; the other is NULL, which
#: matches nothing.
_GRANT_MATCH = (
    'SELECT * FROM secrets.grants AS g'  # noqa: S608
    ' WHERE organization_id = %(org)s AND enabled'
    ' AND %(binding)s = ANY(binding_ids)'
    ' AND (%(agent)s::TEXT = ANY(agent_ids)'
    ' OR %(workflow)s::TEXT = ANY(workflow_ids))'
    ' AND %(purpose)s = ANY(purposes)'
    ' AND %(mode)s = ANY(delivery_modes)'
    ' AND ' + PROJECTS_ALLOWED
)


#: The ``period_started_at`` of a resolution made for a task that had
#: none: no handoff or reopen yet.
_NO_PERIOD = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)

#: The task ``t`` no longer has a use for the resolution ``r``: it is
#: closed, or it went to a person or to another agent, or it went away
#: and came back (a new period). A row made before the period column
#: (NULL) is not checked. Pass ``_NO_PERIOD`` as ``%(no_period)s``.
_REASSIGNED = (
    "(t.status = 'closed' OR t.assignee_kind = 'person'"
    ' OR t.agent_id IS DISTINCT FROM r.agent_id'
    ' OR r.period_started_at <>'
    ' COALESCE(t.period_started_at, %(no_period)s))'
)

#: A revocation attempt this recent is still running (or the sweep
#: retries it later): the sweep retry claim and the release paths skip
#: the row, so only one revocation runs.
_ATTEMPT_WINDOW = "INTERVAL '60 seconds'"

#: ``SET`` item of an expire or release ``UPDATE`` on ``r``: claim a
#: pending or failed revocation that has no attempt in progress. The new
#: attempt time keeps the sweep retry and the other release paths off
#: the row. A lease that :meth:`Broker._finish` revokes is not claimed.
_CLAIM_REVOCATION = (
    'revocation_attempted_at = CASE WHEN'
    " r.revocation_state IN ('pending', 'failed')"
    ' AND (r.revocation_attempted_at IS NULL'
    ' OR r.revocation_attempted_at < NOW() - ' + _ATTEMPT_WINDOW + ')'
    ' THEN NOW() ELSE r.revocation_attempted_at END'
)

#: Return column of an ``UPDATE`` that sets :data:`_CLAIM_REVOCATION`:
#: this statement claimed the revocation, so revoke the lease now.
#: NOW() is the same for a full transaction, but the sweep claiming
#: UPDATEs need state pending or active and set another state, and the
#: other paths claim once per transaction, so no row is claimed twice.
_REVOKE_NOW = (
    "r.revocation_state IN ('pending', 'failed')"
    ' AND r.revocation_attempted_at = NOW() AS revoke_now'
)


def _target_allowed(binding: Row, mode: str, target: str | None) -> bool:
    """A binding's target list limits every mode but file_descriptor
    and ``http_header``, whose host must be in ``allowed_hosts``."""
    if mode == HTTP_HEADER:
        return target is not None and target in binding['allowed_hosts']
    targets: list[str] = binding['allowed_delivery_targets']
    return (
        mode == 'file_descriptor'
        or target is None
        or not targets
        or target in targets
    )


def required_capability(credential_class: str) -> providers.Capability:
    return (
        'dynamic_issuance'
        if credential_class == 'dynamic'
        else 'static_retrieval'
    )


async def _fetch(
    conn: Conn, query: typing.LiteralString, params: typing.Any
) -> list[Row]:
    async with conn.cursor(row_factory=rows.dict_row) as cur:
        await cur.execute(query, params)
        return await cur.fetchall()


async def _fetch_one(
    conn: Conn, query: typing.LiteralString, params: typing.Any
) -> Row | None:
    found = await _fetch(conn, query, params)
    return found[0] if found else None


def _check_binding(binding: Row | None, reference: Reference) -> Row:
    if binding is None:
        raise providers.BrokerError('secret_binding_not_found')
    if not binding['enabled']:
        raise providers.BrokerError('secret_binding_disabled')
    # A binding with a field list gives only those fields (without a
    # ``#field``, all of them: :func:`filter_fields`); a binding without
    # one gives the whole value only. Field names are not secret, so the
    # refusal names them.
    allowed: list[str] = binding['allowed_fields']
    if reference.field is not None and reference.field not in allowed:
        raise providers.BrokerError(
            'secret_field_not_allowed',
            hint=(
                'use one of ' + ', '.join(f'#{name}' for name in allowed)
                if allowed
                else 'the secret has no fields, request it without #<field>'
            ),
        )
    return binding


def filter_fields(
    material: providers.Material, binding: Row, field: str | None
) -> None:
    """Keep only the allowed members of a request without a ``#field``:
    the material becomes a JSON object with only them.

    Raises:
        BrokerError: The binding has a field list and the value is not
            a JSON object.

    """
    allowed: list[str] = binding['allowed_fields']
    if field is not None or not allowed:
        return
    try:
        document = orjson.loads(material.value)
    except orjson.JSONDecodeError:
        document = None
    if not isinstance(document, dict):
        raise providers.BrokerError(
            'secret_materialization_failed', 'not_a_json_object'
        )
    material.value = orjson.dumps(
        {
            k: v
            for k, v in typing.cast(dict[str, typing.Any], document).items()
            if k in allowed
        }
    )


def _check_header_value(
    material: providers.Material, field: str | None
) -> None:
    """A header gets one string: a ``#field``, or a value that is not a
    JSON object or array.

    Raises:
        BrokerError: ``secret_field_not_allowed``: the value has
            fields, and the reference names none.

    """
    if field is not None:
        return
    try:
        document = orjson.loads(material.value)
    except orjson.JSONDecodeError:
        return
    if isinstance(document, (dict, list)):
        raise providers.BrokerError(
            'secret_field_not_allowed',
            'field_required',
            hint='Name one field of the secret: secret://...#<field>',
        )


def _refuse_provider_key(binding: Row) -> None:
    """A provider key, and the credential of an MCP server, are for
    imbi-api only: no grant gives them to a task."""
    if binding['provider_key_usage']:
        raise providers.BrokerError(
            'secret_access_denied', 'provider_key_binding'
        )
    if binding['mcp_server_usage']:
        raise providers.BrokerError(
            'secret_access_denied', 'mcp_server_binding'
        )


def _refuse_retired(purpose: str) -> None:
    """Refuse a retired purpose, also for a resolution made before."""
    if purpose in RETIRED_PURPOSES:
        raise providers.BrokerError('secret_access_denied', 'retired_purpose')


def _check_provider(provider: Row | None, binding: Row) -> Row:
    if provider is None or not provider['enabled']:
        raise providers.BrokerError('secret_provider_disabled')
    plugin = providers.get(provider['type'])
    needed = required_capability(binding['credential_class'])
    if needed not in plugin.capabilities:
        raise providers.BrokerError(
            'operation_not_supported', f'missing_{needed}'
        )
    return provider


def _check_request(purpose: str, delivery_mode: str, ttl_seconds: int) -> None:
    """The checks of every request that need no stored row.

    Raises:
        BrokerError: The purpose, the delivery mode, or the lifetime is
            not allowed.

    """
    if not PURPOSE.fullmatch(purpose):
        raise providers.BrokerError('secret_access_denied', 'invalid_purpose')
    _refuse_retired(purpose)
    if delivery_mode not in DELIVERY_MODES:
        raise providers.BrokerError('delivery_mode_not_allowed')
    if purpose in SETUP_PURPOSES and delivery_mode != 'file_descriptor':
        # A backstop to the grants: a setup secret never goes into the
        # environment of a command that the model chose.
        raise providers.BrokerError(
            'delivery_mode_not_allowed', 'setup_purpose_file_descriptor_only'
        )
    if ttl_seconds < 1 or ttl_seconds > MAX_TTL_SECONDS:
        raise providers.BrokerError('requested_ttl_too_large')


def _check_swarm_purpose(purpose: str, context: ResolutionContext) -> None:
    """A swarm purpose only for a task of a swarm run. The planner
    gets ``swarm_read`` only; each other swarm task needs a project, as
    a GitHub ``swarm_read`` token with no project covers the
    installation.

    Raises:
        BrokerError: ``secret_access_denied``.

    """
    if purpose not in SWARM_PURPOSES:
        return
    kind = context.swarm_task_kind
    if (
        kind is None
        or (kind == swarm_service.PLANNER_KIND and purpose != 'swarm_read')
        or (kind != swarm_service.PLANNER_KIND and not context.project_ids)
    ):
        raise providers.BrokerError(
            'secret_access_denied', 'swarm_purpose_not_allowed'
        )


def _model_key_decision(ai_provider_id: str) -> Decision:
    """The decision for :data:`model_key.REFERENCE`: the AI provider that
    the claim pinned on the task. No binding and no grant apply; the
    claim authorized the model (ADR 0022 amendment)."""
    binding, provider = model_key.decision_rows(ai_provider_id)
    return Decision(binding, provider, {'id': None}, ai_provider_id)


async def evaluate(
    conn: Conn,
    organization_id: str,
    agent_id: str | None,
    project_ids: abc.Sequence[str],
    reference: Reference,
    purpose: str,
    delivery_mode: str,
    ttl_seconds: int,
    delivery_target: str | None = None,
    *,
    workflow_id: str | None = None,
    org_wide: bool = True,
) -> Decision:
    """Return the decision for a request, or raise the denial.

    The subject is ``agent_id`` or ``workflow_id``, never both. With
    ``org_wide`` false, a grant with no project ids does not apply. No
    provider call. The binding row is locked ``FOR SHARE`` until the
    transaction ends, so it cannot be deleted under a new resolution.

    Raises:
        BrokerError: The request is denied.

    """
    if (agent_id is None) == (workflow_id is None):
        raise providers.BrokerError('secret_access_denied', 'missing_context')
    _check_request(purpose, delivery_mode, ttl_seconds)
    binding = _check_binding(
        await _fetch_one(
            conn,
            'SELECT * FROM secrets.bindings'
            ' WHERE organization_id = %s AND reference = %s FOR SHARE',
            (organization_id, reference.binding),
        ),
        reference,
    )
    _refuse_provider_key(binding)
    provider = _check_provider(
        await _fetch_one(
            conn,
            'SELECT * FROM secrets.providers'
            ' WHERE id = %s AND organization_id = %s',
            (binding['provider_id'], organization_id),
        ),
        binding,
    )
    if delivery_mode not in binding['allowed_delivery_modes']:
        raise providers.BrokerError('delivery_mode_not_allowed')
    if not _target_allowed(binding, delivery_mode, delivery_target):
        raise providers.BrokerError(
            'delivery_mode_not_allowed', 'target_not_allowed'
        )
    if ttl_seconds > binding['max_ttl_seconds']:
        raise providers.BrokerError('requested_ttl_too_large')
    grants = await _fetch(
        conn,
        _GRANT_MATCH,
        {
            'org': organization_id,
            'binding': binding['id'],
            'agent': agent_id,
            'workflow': workflow_id,
            'purpose': purpose,
            'mode': delivery_mode,
            'projects': list(project_ids),
            'org_wide': org_wide,
        },
    )
    if not grants:
        raise providers.BrokerError('secret_access_denied', 'no_grant')
    if len(grants) > 1:
        raise providers.BrokerError('secret_access_denied', 'ambiguous_grants')
    if ttl_seconds > grants[0]['max_ttl_seconds']:
        raise providers.BrokerError('requested_ttl_too_large')
    return Decision(binding, provider, grants[0])


async def _check_task(conn: Conn, context: ResolutionContext) -> Row:
    """The task must be open and match the trusted context. Return its
    row, with the AI provider that the claim pinned.

    The lock serializes the check with ``TicketStore.delete``. It is the
    lock that the task event write takes later in the transaction, so
    two writers do not deadlock on a lock upgrade.
    """
    task = await _fetch_one(
        conn,
        'SELECT organization_id, agent_id, status, ai_provider_id,'
        ' period_started_at, origin_kind FROM tickets.tickets'
        ' WHERE id = %s FOR UPDATE',
        (context.task_id,),
    )
    if task is None or (
        task['organization_id'],
        task['agent_id'],
        await _task_project_ids(
            conn, context.organization_id, context.task_id
        ),
    ) != (context.organization_id, context.agent_id, set(context.project_ids)):
        raise providers.BrokerError(
            'resolution_context_mismatch', 'task_mismatch'
        )
    if task['status'] == 'closed':
        raise providers.BrokerError('secret_access_denied', 'task_closed')
    return task


async def _task_project_ids(
    conn: Conn, organization_id: str, task_id: uuid.UUID
) -> set[str]:
    """Return the project ids of a task.

    Call it after the task row is locked, in a new statement, so it
    sees a project change that committed while the lock waited.
    """
    cur = await conn.execute(
        'SELECT project_id FROM tickets.ticket_projects'
        ' WHERE organization_id = %s AND ticket_id = %s',
        (organization_id, task_id),
    )
    return {row[0] for row in await cur.fetchall()}


def _event(
    event_type: audit.EventType,
    row: Row,
    *,
    result: audit.Result = 'succeeded',
    reason: str = '',
    actor: str = '',
) -> audit.Event:
    """Return an audit event with the ids of a resolution row."""

    def text(key: str) -> str:
        value = row.get(key)
        return '' if value is None else str(value)

    return audit.Event(
        organization_id=row['organization_id'],
        type=event_type,
        result=result,
        reason=reason,
        actor=actor or f'runner:{text("runner_id")}',
        agent_id=text('agent_id'),
        project_id=','.join(row.get('project_ids') or ()),
        task_id=text('task_id'),
        runner_id=text('runner_id'),
        provider_id=text('provider_id') or text('ai_provider_id'),
        binding_id=text('binding_id'),
        grant_id=text('grant_id'),
        resolution_id=text('id'),
        purpose=text('purpose'),
        delivery_mode=text('delivery_mode'),
    )


type TaskEvent = tuple[Row, Row]


def _task_actor(actor: str, agent_id: str) -> task_store.Actor:
    if actor.startswith('runner:'):
        return task_store.Actor('agent', agent_id, 'harness')
    if actor == 'system':
        return task_store.Actor('system', 'imbi', 'harness')
    return task_store.Actor('human', actor, 'api')


async def _write(
    conn: Conn,
    event_type: audit.EventType,
    row: Row,
    *,
    result: audit.Result = 'succeeded',
    reason: str = '',
    actor: str = '',
) -> list[TaskEvent]:
    """Write the audit event of a resolution step in the transaction of
    ``conn``, and its task event when the task shows that step.

    Return the task event, to publish after the commit.
    """
    event = _event(event_type, row, result=result, reason=reason, actor=actor)
    await audit.write(conn, [event])
    action = _TASK_ACTIONS.get(event_type)
    if action is None:
        return []
    # A runner renews the model key every few minutes, also while the task
    # waits for a person. Only a refusal or a failure is news on the task.
    if row.get('reference') == model_key.REFERENCE and result == 'succeeded':
        return []
    written = await task_store.append_event(
        conn,
        row['organization_id'],
        row['task_id'],
        TASK_EVENT_TYPE,
        {
            'action': action,
            'resolution_id': event.resolution_id or None,
            'reference': row.get('reference'),
            'purpose': row.get('purpose'),
            'delivery_mode': row.get('delivery_mode'),
            'result': event.result,
            'reason': event.reason or None,
        },
        _task_actor(event.actor, row['agent_id']),
    )
    return [] if written is None else [written]


async def _publish(task_events: list[TaskEvent]) -> None:
    """Publish task events after their commit. Never raises."""
    for task, event in task_events:
        await log.publish(task, [event])


def _new_handle() -> str:
    return _HANDLE_PREFIX + secrets.token_urlsafe(32)


# --- The service ----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class McpServerTarget:
    """Where and how an MCP server sends its credential: the binding
    pins it. A change of the auth type moves the secret to another
    destination (a header to ``url`` or a token request to
    ``token_url``), and ``verify_ssl`` off lets a third party read it."""

    id: str
    url: str
    token_url: str | None = None
    auth_type: str = 'none'
    verify_ssl: bool = True


def mcp_usage_entry(server: McpServerTarget) -> dict[str, typing.Any]:
    """The stored form of a server in ``mcp_server_usage.servers``."""
    return dataclasses.asdict(server)


def _check_mcp_usage(binding: Row, server: McpServerTarget) -> None:
    """The binding must list the server, at its current destination.

    Raises:
        BrokerError: ``secret_access_denied``.

    """
    usage: dict[str, typing.Any] = binding['mcp_server_usage'] or {}
    entry = next(
        (e for e in usage.get('servers', []) if e.get('id') == server.id),
        None,
    )
    if entry is None:
        raise providers.BrokerError(
            'secret_access_denied', 'mcp_server_not_listed'
        )
    if entry != mcp_usage_entry(server):
        raise providers.BrokerError('secret_access_denied', 'mcp_server_moved')
    if binding['credential_class'] == 'dynamic':
        raise providers.BrokerError(
            'secret_access_denied', 'dynamic_mcp_binding'
        )


class Broker:
    """Create, materialize, release, and expire resolutions."""

    def __init__(self, pool: Pool) -> None:
        self._pool = pool
        self._model_keys = model_key.ModelKeyProvider(pool)

    async def vendor_token(
        self,
        db: typing.Any,
        organization_id: str,
        exchanger: plugin_identity.TokenExchanger,
        target: dict[str, typing.Any],
        *,
        agent_id: str,
    ) -> plugin_identity.AccessToken:
        """Mint a vendor access token for an agent (WIF plan 4.4).

        Raises:
            BrokerError: ``secret_provider_unavailable`` when the refusal
                is retryable, else ``secret_materialization_failed``.
                The reason is the :class:`IdentityError` reason.

        """
        from imbi.api.secret_broker import identity, store

        try:
            return await identity.vendor_token(
                db,
                store.SecretStore(self._pool),
                organization_id,
                exchanger,
                target,
                agent_id=agent_id,
            )
        except plugin_identity.IdentityError as err:
            raise providers.BrokerError(
                'secret_provider_unavailable'
                if err.retryable
                else 'secret_materialization_failed',
                err.reason,
            ) from None

    async def create_resolution(
        self, context: ResolutionContext, request: ResolutionRequest
    ) -> Created:
        """Create a resolution and return its handle.

        A repeat with the same ``idempotency_key`` for the task gives
        the first resolution a new handle, while nothing has used it.
        The old handle stops working.

        Raises:
            BrokerError: The request is denied.

        """
        context_row: Row = {
            'organization_id': context.organization_id,
            'agent_id': context.agent_id,
            'project_ids': list(context.project_ids),
            'task_id': context.task_id,
            'runner_id': context.runner_id,
            'purpose': request.purpose,
            'delivery_mode': request.delivery_mode,
        }
        with contextlib.suppress(providers.BrokerError):
            context_row['reference'] = str(parse_reference(request.reference))
        try:
            for attempt in (1, 2):
                try:
                    created, task_events = await self._create(context, request)
                    break
                except psycopg.errors.UniqueViolation as err:
                    # A concurrent create with the same key won the race:
                    # the second attempt takes the repeat path.
                    if (
                        err.diag.constraint_name
                        != 'resolutions_task_idempotency_key'
                        or attempt == 2
                    ):
                        raise
            else:  # pragma: no cover - the loop breaks or raises
                raise RuntimeError('unreachable')
        except providers.BrokerError as err:
            await self._record(
                'secret_resolution_denied',
                context_row,
                result='denied',
                reason=err.reason,
            )
            raise
        await _publish(task_events)
        return created

    async def _create(
        self, context: ResolutionContext, request: ResolutionRequest
    ) -> tuple[Created, list[TaskEvent]]:
        if not (
            context.organization_id
            and context.agent_id
            and context.runner_id
            and context.task_id
        ):
            raise providers.BrokerError(
                'secret_access_denied', 'missing_context'
            )
        _check_swarm_purpose(request.purpose, context)
        if request.delivery_mode == HTTP_HEADER:
            raise providers.BrokerError(
                'delivery_mode_not_allowed', 'workflow_delivery_only'
            )
        reference = parse_reference(request.reference)
        target = check_delivery(request.delivery_mode, request.delivery_target)
        handle = _new_handle()
        async with self._pool.connection() as conn, conn.transaction():
            existing: Row | None = None
            if request.idempotency_key:
                existing = await _fetch_one(
                    conn,
                    'SELECT *, expires_at <= NOW() AS expired'
                    ' FROM secrets.resolutions'
                    ' WHERE task_id = %s AND idempotency_key = %s'
                    ' FOR UPDATE',
                    (context.task_id, request.idempotency_key),
                )
            # Lock the resolution before the task, as materialize and
            # _finish do, so the two paths cannot deadlock.
            task = await _check_task(conn, context)
            if existing is not None:
                repeated = await self._repeat(
                    conn,
                    existing,
                    context,
                    request,
                    str(reference),
                    handle,
                )
                return _created(repeated, handle), await _write(
                    conn, 'secret_resolution_allowed', repeated
                )
            if str(reference) == model_key.REFERENCE:
                _check_request(
                    request.purpose, request.delivery_mode, request.ttl_seconds
                )
                decision = _model_key_decision(
                    model_key.pinned(task, request.purpose)
                )
            else:
                decision = await evaluate(
                    conn,
                    context.organization_id,
                    context.agent_id,
                    context.project_ids,
                    reference,
                    request.purpose,
                    request.delivery_mode,
                    request.ttl_seconds,
                    target,
                    org_wide=org_wide_allowed(task['origin_kind']),
                )
            row = await _fetch_one(
                conn,
                'INSERT INTO secrets.resolutions (id, organization_id,'
                ' binding_id, grant_id, provider_id, ai_provider_id,'
                ' reference, field, agent_id, project_ids, task_id,'
                ' period_started_at, runner_id, purpose, delivery_mode,'
                ' delivery_target, ttl_seconds, handle_hash,'
                ' idempotency_key, repository, expires_at)'
                ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                ' %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                ' NOW() + make_interval(secs => %s)) RETURNING *',
                (
                    uuid.uuid4(),
                    context.organization_id,
                    decision.binding['id'],
                    decision.grant['id'],
                    decision.provider['id'],
                    decision.ai_provider_id,
                    str(reference),
                    reference.field,
                    context.agent_id,
                    list(context.project_ids),
                    context.task_id,
                    task['period_started_at'] or _NO_PERIOD,
                    context.runner_id,
                    request.purpose,
                    request.delivery_mode,
                    target,
                    request.ttl_seconds,
                    _digest(_HANDLE_LABEL, handle),
                    request.idempotency_key,
                    request.repository,
                    request.ttl_seconds,
                ),
            )
            if row is None:  # pragma: no cover - RETURNING yields a row
                raise RuntimeError('resolution insert returned no row')
            task_events = await _write(conn, 'secret_resolution_allowed', row)
        return _created(row, handle), task_events

    async def _repeat(
        self,
        conn: Conn,
        row: Row,
        context: ResolutionContext,
        request: ResolutionRequest,
        reference: str,
        handle: str,
    ) -> Row:
        """Give an unused resolution a new handle for a repeat."""
        if (
            row['runner_id'],
            row['reference'],
            row['purpose'],
            row['delivery_mode'],
            row['delivery_target'],
            row['ttl_seconds'],
            row['repository'],
            set(row['project_ids']),
        ) != (
            context.runner_id,
            reference,
            request.purpose,
            request.delivery_mode,
            check_delivery(request.delivery_mode, request.delivery_target),
            request.ttl_seconds,
            request.repository,
            set(context.project_ids),
        ):
            raise providers.BrokerError(
                'resolution_context_mismatch', 'idempotency_key_reused'
            )
        _refuse_retired(row['purpose'])
        if row['state'] == 'expired' or row['expired']:
            raise providers.BrokerError('resolution_expired')
        if row['state'] != 'active' or row['materialization_count']:
            raise providers.BrokerError('resolution_already_used')
        await conn.execute(
            'UPDATE secrets.resolutions SET handle_hash = %s WHERE id = %s',
            (_digest(_HANDLE_LABEL, handle), row['id']),
        )
        return row

    async def materialize(
        self, executor: ExecutorContext, request: MaterializeRequest
    ) -> Materialization:
        """Return the material of a resolution, at most its limit times.

        The handle and the nonce are consumed in one transaction before
        the provider call, so concurrent calls cannot both succeed. A
        provider failure marks the resolution ``failed``: the runner
        asks for a new one.

        Raises:
            BrokerError: The handle is not valid, the context does not
                match, a resource is disabled, or the provider failed.

        """
        row: Row | None = None
        try:
            async with self._pool.connection() as conn, conn.transaction():
                row = await _fetch_one(
                    conn,
                    'SELECT *, expires_at <= NOW() AS expired'
                    ' FROM secrets.resolutions WHERE handle_hash = %s'
                    ' FOR UPDATE',
                    (_digest(_HANDLE_LABEL, request.handle),),
                )
                if row is None:
                    raise providers.BrokerError('resolution_not_found')
                decision = await self._check_materialize(
                    conn, row, executor, request
                )
                await conn.execute(
                    'UPDATE secrets.resolutions'
                    ' SET materialization_count = materialization_count + 1,'
                    ' last_materialized_at = NOW(),'
                    ' materializing_since = NOW() WHERE id = %s',
                    (row['id'],),
                )
        except providers.BrokerError as err:
            if row is not None:
                await self._record(
                    'secret_materialized',
                    row,
                    result='denied',
                    reason=err.reason,
                )
            raise
        material, members = await self._resolve(row, decision)
        return Materialization(row, material, members)

    async def _check_materialize(
        self,
        conn: Conn,
        row: Row,
        executor: ExecutorContext,
        request: MaterializeRequest,
    ) -> Decision:
        if row['runner_id'] != executor.runner_id or (
            row['task_id'],
            row['agent_id'],
            row['purpose'],
        ) != (
            request.task_id,
            request.agent_id,
            request.purpose,
        ):
            raise providers.BrokerError('resolution_context_mismatch')
        _refuse_retired(row['purpose'])
        if row['state'] == 'expired' or row['expired']:
            raise providers.BrokerError('resolution_expired')
        if (
            row['state'] != 'active'
            or row['materialization_count'] >= row['materialization_limit']
        ):
            raise providers.BrokerError('resolution_already_used')
        cur = await conn.execute(
            'INSERT INTO secrets.nonces (nonce_hash, resolution_id)'
            ' VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1',
            (_digest(_NONCE_LABEL, request.nonce), row['id']),
        )
        if await cur.fetchone() is None:
            raise providers.BrokerError(
                'resolution_already_used', 'nonce_replay'
            )
        # The current state of the task and every resource, not the
        # state at create.
        task = await _check_task(
            conn,
            ResolutionContext(
                organization_id=row['organization_id'],
                agent_id=row['agent_id'],
                project_ids=tuple(row['project_ids']),
                task_id=row['task_id'],
                runner_id=row['runner_id'],
            ),
        )
        if row['ai_provider_id'] is not None:
            model_key.recheck(task, row['ai_provider_id'])
            return _model_key_decision(row['ai_provider_id'])
        reference = parse_reference(row['reference'])
        binding = _check_binding(
            await _fetch_one(
                conn,
                'SELECT * FROM secrets.bindings'
                ' WHERE id = %s AND organization_id = %s',
                (row['binding_id'], row['organization_id']),
            ),
            reference,
        )
        _refuse_provider_key(binding)
        if (
            binding['reference'] != reference.binding
            or binding['provider_id'] != row['provider_id']
            or row['delivery_mode'] not in binding['allowed_delivery_modes']
            or not _target_allowed(
                binding, row['delivery_mode'], row['delivery_target']
            )
        ):
            raise providers.BrokerError(
                'secret_access_denied', 'binding_changed'
            )
        provider = _check_provider(
            await _fetch_one(
                conn,
                'SELECT * FROM secrets.providers'
                ' WHERE id = %s AND organization_id = %s',
                (row['provider_id'], row['organization_id']),
            ),
            binding,
        )
        grant = await _fetch_one(
            conn,
            _GRANT_MATCH + ' AND id = %(grant)s',
            {
                'org': row['organization_id'],
                'binding': row['binding_id'],
                'agent': row['agent_id'],
                'workflow': None,
                'purpose': row['purpose'],
                'mode': row['delivery_mode'],
                'projects': row['project_ids'],
                'org_wide': org_wide_allowed(task['origin_kind']),
                'grant': row['grant_id'],
            },
        )
        if grant is None:
            raise providers.BrokerError(
                'secret_access_denied', 'grant_changed'
            )
        return Decision(binding, provider, grant)

    async def _resolve(
        self, row: Row, decision: Decision
    ) -> tuple[providers.Material, dict[str, str]]:
        """Call the provider and keep its lease. Marks a failure.

        Return the material and its members (:func:`env_members`).
        """
        plugin = (
            self._model_keys
            if decision.ai_provider_id is not None
            else providers.get(decision.provider['type'])
        )
        config = decision.provider['config']
        try:
            material = await plugin.resolve(
                config,
                decision.binding['locator'],
                row['field'],
                providers.ResolveContext(
                    organization_id=row['organization_id'],
                    task_id=row['task_id'],
                    project_ids=tuple(row['project_ids']),
                    purpose=row['purpose'],
                    ttl_seconds=row['ttl_seconds'],
                    credential_class=decision.binding['credential_class'],
                    binding_id=decision.binding['id'],
                    repository=row.get('repository'),
                    agent_id=row['agent_id'],
                ),
            )
            try:
                filter_fields(material, decision.binding, row['field'])
            except providers.BrokerError:
                await self._revoke_unsaved(row, plugin, config, material)
                raise
            members = env_members(material, decision.binding, row)
            select_target_member(material, row)
            now = datetime.datetime.now(datetime.UTC)
            expired = (
                material.credential_expires_at is not None
                and material.credential_expires_at <= now
            )
            await self._finish(row, plugin, config, material, expired)
            if expired:
                raise providers.BrokerError(
                    'secret_materialization_failed', 'credential_expired'
                )
        except providers.BrokerError as err:
            await self._fail(row, err)
            raise
        except Exception as exc:  # noqa: BLE001 - translated below
            # The type only: a provider message could hold a value.
            LOGGER.error(
                'Provider %s failed: %s',
                decision.provider['type'],
                type(exc).__name__,
            )
            failure = providers.BrokerError(
                'secret_materialization_failed', 'provider_error'
            )
            await self._fail(row, failure)
            raise failure from None
        return material, members

    async def _finish(
        self,
        row: Row,
        plugin: providers.Provider,
        config: dict[str, typing.Any],
        material: providers.Material,
        expired: bool,
    ) -> None:
        """Check the state again after the provider call; keep the lease.

        The resolution is locked ``FOR UPDATE``, and its task and runner
        ``FOR SHARE``, so a release, a task close, or fencing that ran
        during the provider call is seen here. When the resolution is
        no longer ``active``, its task is closed, is not with the agent
        of the resolution, or has other projects
        than at create, or its runner is not
        live (``idle`` or ``busy``, as for the executor credential), the
        material is not returned. A revocable lease is saved on the row
        as ``pending`` and revoked at once; when that revocation fails,
        it stays ``failed`` and the sweep tries it again. When the lease
        cannot be saved, it is revoked at once with no retry. The
        audit event of a materialization that succeeds (``active`` and
        not ``expired``) commits with the lease.
        """
        lease_id = material.lease_id
        task_events: list[TaskEvent] = []
        rejected: Row | None = None
        try:
            async with self._pool.connection() as conn, conn.transaction():
                active = await _still_usable(conn, row)
                await conn.execute(
                    'UPDATE secrets.resolutions'
                    ' SET materializing_since = NULL WHERE id = %s',
                    (row['id'],),
                )
                if lease_id is not None:
                    # A rejected lease is kept too, so the sweep can
                    # retry its revocation. The attempt time keeps the
                    # sweep retry and the release paths off the row
                    # while the revocation below runs.
                    saved = await _fetch_one(
                        conn,
                        'UPDATE secrets.resolutions SET lease_id = %s,'
                        ' revocation_state = %s, credential_expires_at = %s,'
                        ' revocation_attempted_at = CASE WHEN %s THEN NOW()'
                        ' ELSE revocation_attempted_at END'
                        ' WHERE id = %s RETURNING *',
                        (
                            encryption.encrypt_token(lease_id),
                            'pending'
                            if material.revocable
                            else 'not_applicable',
                            material.credential_expires_at,
                            not active,
                            row['id'],
                        ),
                    )
                    if not active and material.revocable:
                        rejected = saved
                if active and not expired:
                    task_events = await _write(
                        conn, 'secret_materialized', row
                    )
        except Exception as exc:  # noqa: BLE001 - revoked and reported
            # No traceback anywhere here: frames hold the lease id.
            LOGGER.error(
                'Resolution %s: lease not saved: %s',
                row['id'],
                type(exc).__name__,
            )
            await self._revoke_unsaved(row, plugin, config, material)
            raise providers.BrokerError(
                'secret_materialization_failed', 'lease_not_saved'
            ) from None
        await _publish(task_events)
        if not active:
            if rejected is not None:
                await self._revoke(rejected)
            raise providers.BrokerError(
                'secret_materialization_failed', 'resolution_released'
            )

    async def _revoke_unsaved(
        self,
        row: Row,
        plugin: providers.Provider,
        config: dict[str, typing.Any],
        material: providers.Material,
    ) -> None:
        """Revoke a lease that no row records."""
        if material.lease_id is None or not material.revocable:
            return
        try:
            await plugin.revoke(config, material.lease_id)
        except Exception:  # noqa: BLE001 - reported below
            LOGGER.error('Resolution %s: unsaved lease not revoked', row['id'])

    async def _fail(self, row: Row, err: providers.BrokerError) -> None:
        task_events: list[TaskEvent] = []
        try:
            async with self._pool.connection() as conn:
                await conn.execute(
                    'UPDATE secrets.resolutions SET materializing_since ='
                    " NULL, state = CASE WHEN state = 'active' THEN 'failed'"
                    ' ELSE state END, failure_reason = CASE WHEN state ='
                    " 'active' THEN %s ELSE failure_reason END,"
                    ' handle_hash = NULL WHERE id = %s',
                    (err.reason, row['id']),
                )
                task_events = await _write(
                    conn,
                    'secret_materialized',
                    row,
                    result='failed',
                    reason=err.reason,
                )
        except Exception as exc:  # noqa: BLE001 - the handle is used up
            LOGGER.error(
                'Resolution %s: state not saved: %s',
                row['id'],
                type(exc).__name__,
            )
        await _publish(task_events)

    async def release(
        self,
        resolution_id: uuid.UUID,
        *,
        reason: str,
        actor: str,
        organization_id: str | None = None,
        runner_id: str | None = None,
    ) -> Row:
        """Release a resolution and revoke its provider lease.

        Idempotent. ``organization_id`` scopes a management call and
        ``runner_id`` an executor call. A revocation failure does not
        fail the release: it stays ``failed`` on the row.

        Raises:
            BrokerError: ``resolution_not_found``.

        """
        task_events: list[TaskEvent] = []
        async with self._pool.connection() as conn, conn.transaction():
            row = await _fetch_one(
                conn,
                'SELECT * FROM secrets.resolutions WHERE id = %s'
                ' AND (%s::TEXT IS NULL OR organization_id = %s)'
                ' AND (%s::TEXT IS NULL OR runner_id = %s) FOR UPDATE',
                (
                    resolution_id,
                    organization_id,
                    organization_id,
                    runner_id,
                    runner_id,
                ),
            )
            if row is None:
                raise providers.BrokerError('resolution_not_found')
            released = row['state'] in ('pending', 'active')
            if released:
                row = await _fetch_one(
                    conn,
                    "UPDATE secrets.resolutions SET state = 'released',"
                    ' handle_hash = NULL, released_at = NOW(),'
                    ' release_reason = %s WHERE id = %s RETURNING *',
                    (reason, resolution_id),
                )
                task_events = await _write(
                    conn,
                    'secret_resolution_released',
                    typing.cast(Row, row),
                    actor=actor,
                )
            row = await _fetch_one(
                conn,
                'UPDATE secrets.resolutions AS r SET '  # noqa: S608
                + _CLAIM_REVOCATION
                + ' WHERE r.id = %s RETURNING r.*, '
                + _REVOKE_NOW,
                (resolution_id,),
            )
        await _publish(task_events)
        row = typing.cast(Row, row)
        if row['revoke_now']:
            await self._revoke(row, actor)
        return typing.cast(Row, await self.get(row['id']))

    async def revoke_provider_lease(
        self, organization_id: str, resolution_id: uuid.UUID, actor: str
    ) -> Row:
        """Revoke the provider lease of a resolution now.

        Raises:
            BrokerError: ``resolution_not_found``,
                ``provider_lease_not_revocable``, or
                ``provider_revocation_failed``.

        """
        row = await self.get(resolution_id)
        if row is None or row['organization_id'] != organization_id:
            raise providers.BrokerError('resolution_not_found')
        if row['revocation_state'] == 'not_applicable':
            raise providers.BrokerError('provider_lease_not_revocable')
        if row['revocation_state'] != 'succeeded' and not await self._revoke(
            row, actor
        ):
            raise providers.BrokerError('provider_revocation_failed')
        return typing.cast(Row, await self.get(resolution_id))

    async def _revoke(self, row: Row, actor: str = 'system') -> bool:
        """Revoke a provider lease and record the result."""
        reason = None
        try:
            async with self._pool.connection() as conn:
                provider = await _fetch_one(
                    conn,
                    'SELECT * FROM secrets.providers'
                    ' WHERE id = %s AND organization_id = %s',
                    (row['provider_id'], row['organization_id']),
                )
            if provider is None:
                raise providers.BrokerError(
                    'provider_revocation_failed', 'no_provider'
                )
            await providers.get(provider['type']).revoke(
                provider['config'],
                encryption.decrypt_token(typing.cast(str, row['lease_id'])),
            )
        except providers.BrokerError as err:
            reason = err.reason
        except Exception as exc:  # noqa: BLE001 - recorded as failed
            # No traceback: the provider frames hold the lease id.
            LOGGER.error(
                'Resolution %s: revocation failed: %s',
                row['id'],
                type(exc).__name__,
            )
            reason = 'provider_error'
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions SET revocation_state = %s,'
                ' revocation_reason = %s, revocation_attempted_at = NOW()'
                ' WHERE id = %s',
                ('failed' if reason else 'succeeded', reason, row['id']),
            )
            await _write(
                conn,
                'secret_lease_revocation_failed'
                if reason
                else 'secret_lease_revoked',
                row,
                result='failed' if reason else 'succeeded',
                reason=reason or '',
                actor=actor,
            )
        return reason is None

    async def release_runner_resolutions(
        self, runner_id: str | uuid.UUID
    ) -> bool:
        """Release every open resolution of a runner and revoke leases.

        The fencer of the lease sweep (ADR 0022,
        :func:`imbi.api.harness.sweeper.register_fencer`): return
        ``True`` only when no provider
        lease of the runner is left unrevoked and no materialization of
        the runner is in flight. A materialization that finishes after
        this release sees the new state and revokes its own lease
        (:meth:`_finish`), so the fencer calls again until ``True``.
        A mark older than :data:`MATERIALIZE_TIMEOUT` is a crashed call
        and does not hold the chain.
        """
        runner_id = str(runner_id)
        async with self._pool.connection() as conn:
            released = await _fetch(
                conn,
                "UPDATE secrets.resolutions SET state = 'released',"
                ' handle_hash = NULL, released_at = NOW(),'
                " release_reason = 'runner_fenced'"
                " WHERE runner_id = %s AND state IN ('pending', 'active')"
                ' RETURNING *',
                (runner_id,),
            )
            pending = await _fetch(
                conn,
                'UPDATE secrets.resolutions AS r SET '  # noqa: S608
                + _CLAIM_REVOCATION
                + ' WHERE r.runner_id = %s'
                " AND r.revocation_state IN ('pending', 'failed')"
                ' RETURNING r.*, ' + _REVOKE_NOW,
                (runner_id,),
            )
            in_flight = await _fetch(
                conn,
                'SELECT id FROM secrets.resolutions WHERE runner_id = %s'
                ' AND materializing_since > NOW() - make_interval('
                'secs => %s) LIMIT 1',
                (runner_id, MATERIALIZE_TIMEOUT),
            )
            task_events = await _release_events(conn, released)
        await _publish(task_events)
        ok = not in_flight
        for row in pending:
            # Not claimed: another attempt owns the lease, so not done.
            ok = row['revoke_now'] and await self._revoke(row) and ok
        return ok

    async def ticket_changed(self, task: Row, _outbox: bool) -> None:
        """Release the resolutions of a ticket that closed or that left
        the agent of the resolution (to a person or to another agent).

        A change hook of the ticket store
        (:func:`imbi.api.tickets.store.register_change_hook`). The hook
        snapshot can be out of date, so the query reads the ticket as
        it is now; when nothing is to release, it changes no row.
        """
        await self.release_task_resolutions(task)

    async def release_task_resolutions(self, task: Row) -> None:
        """Release the open resolutions of a task that closed or that
        left their agent, and revoke their provider leases.

        When it fails, the sweep releases them.
        """
        async with self._pool.connection() as conn:
            # The ticket as it is now, not the snapshot of the hook: it
            # can be back with an agent since. The resolutions of that
            # agent from its current period stay; all others go.
            released = await _fetch(
                conn,
                "UPDATE secrets.resolutions AS r SET state = 'released',"  # noqa: S608
                ' handle_hash = NULL, released_at = NOW(),'
                " release_reason = CASE WHEN t.status = 'closed'"
                " THEN 'task_closed' ELSE 'handed_off' END, "
                + _CLAIM_REVOCATION
                + ' FROM tickets.tickets AS t'
                ' WHERE t.id = r.task_id AND r.task_id = %(task)s'
                ' AND '
                + _REASSIGNED
                + " AND r.state IN ('pending', 'active') RETURNING r.*, "
                + _REVOKE_NOW,
                {'task': task['id'], 'no_period': _NO_PERIOD},
            )
            task_events = await _release_events(conn, released)
        await _publish(task_events)
        for row in released:
            if row['revoke_now']:
                await self._revoke(row)

    async def sweep(self) -> int:
        """Expire resolutions past ``expires_at``, release the open
        resolutions of closed tasks, and retry revocations.

        Return the number expired. A row is returned by one ``UPDATE``
        only, so concurrent sweeps do not change a row twice.
        """
        async with self._pool.connection() as conn:
            expired = await _fetch(
                conn,
                "UPDATE secrets.resolutions AS r SET state = 'expired',"  # noqa: S608
                ' handle_hash = NULL, '
                + _CLAIM_REVOCATION
                + " WHERE r.state IN ('pending', 'active')"
                ' AND r.expires_at <= NOW() RETURNING r.*, ' + _REVOKE_NOW,
                (),
            )
            # The change hook (release_task_resolutions) releases these at
            # once; this catches a task whose hook failed, also when the
            # task went back to an agent since. Materialize refuses them
            # already.
            closed = await _fetch(
                conn,
                "UPDATE secrets.resolutions AS r SET state = 'released',"  # noqa: S608
                ' handle_hash = NULL, released_at = NOW(),'
                " release_reason = CASE WHEN t.status = 'closed'"
                " THEN 'task_closed' ELSE 'handed_off' END, "
                + _CLAIM_REVOCATION
                + ' FROM tickets.tickets AS t'
                ' WHERE t.id = r.task_id'
                ' AND '
                + _REASSIGNED
                + " AND r.state IN ('pending', 'active') RETURNING r.*, "
                + _REVOKE_NOW,
                {'no_period': _NO_PERIOD},
            )
            # Claim the retries: SKIP LOCKED keeps two replicas off one
            # row, and the new revocation_attempted_at keeps the row out
            # of every sweep for the next 60 seconds. The rows that this
            # sweep expired or released are recent, so they are not here.
            retry = await _fetch(
                conn,
                'UPDATE secrets.resolutions'  # noqa: S608
                ' SET revocation_attempted_at = NOW()'
                ' WHERE id IN (SELECT id FROM secrets.resolutions'
                " WHERE revocation_state IN ('pending', 'failed')"
                " AND state IN ('released', 'expired', 'failed')"
                ' AND COALESCE(revocation_attempted_at, released_at,'
                ' expires_at) < NOW() - ' + _ATTEMPT_WINDOW + ' ORDER BY'
                ' created_at LIMIT 100'
                ' FOR UPDATE SKIP LOCKED) RETURNING *',
                (),
            )
            for row in expired:
                await _write(
                    conn, 'secret_resolution_expired', row, actor='system'
                )
            task_events = await _release_events(conn, closed)
        await _publish(task_events)
        for row in expired:
            if row['revoke_now']:
                await self._revoke(row)
        for row in closed:
            if row['revoke_now']:
                await self._revoke(row)
        for row in retry:
            await self._revoke(row)
        return len(expired)

    async def flush_audit(self) -> int:
        """Publish the audit outbox; see :func:`audit.flush`."""
        return await audit.flush(self._pool)

    async def _record(
        self,
        event_type: audit.EventType,
        row: Row,
        *,
        result: audit.Result,
        reason: str,
    ) -> None:
        """Write the events of a step in a transaction of their own.

        For a denial, whose transaction rolls back. Never raises: the
        operation already has its result.
        """
        try:
            async with self._pool.connection() as conn, conn.transaction():
                task_events = await _write(
                    conn, event_type, row, result=result, reason=reason
                )
        except Exception as exc:  # noqa: BLE001 - logged, not raised
            LOGGER.error(
                'Secret audit event %s not saved: %s',
                event_type,
                type(exc).__name__,
            )
            return
        await _publish(task_events)

    async def _record_event(self, event: audit.Event) -> None:
        """Write an audit event that has no resolution row to the
        outbox, in a transaction of its own. Never raises."""
        try:
            await audit.record(self._pool, [event])
        except Exception as exc:  # noqa: BLE001 - logged, not raised
            LOGGER.error(
                'Secret audit event %s not saved: %s',
                event.type,
                type(exc).__name__,
            )

    async def check_provider_key(
        self,
        organization_id: str,
        reference: str,
        *,
        host: str,
        app_id: str,
    ) -> Row:
        """Return the key binding when it is a provider key for the App.

        A key binding has ``provider_key_usage``, which only a principal
        with ``secret_binding:write`` can set. It names the GitHub host
        and the App id that may sign with the key. Called when a
        ``github_app`` binding or provider is written, and again for
        each use.

        Raises:
            BrokerError: ``secret_access_denied`` when the binding is not
                a provider key for this host and App.

        """
        parsed = parse_reference(reference)
        async with self._pool.connection() as conn:
            binding = await _fetch_one(
                conn,
                'SELECT * FROM secrets.bindings'
                ' WHERE organization_id = %s AND reference = %s',
                (organization_id, parsed.binding),
            )
        if binding is None:
            raise providers.BrokerError('secret_binding_not_found')
        usage: dict[str, typing.Any] | None = binding['provider_key_usage']
        if not usage:
            raise providers.BrokerError(
                'secret_access_denied', 'not_a_provider_key'
            )
        if binding['credential_class'] == 'dynamic':
            raise providers.BrokerError(
                'secret_access_denied', 'dynamic_key_binding'
            )
        if (usage.get('host'), usage.get('app_id')) != (host, app_id):
            raise providers.BrokerError(
                'secret_access_denied', 'provider_key_mismatch'
            )
        return binding

    async def provider_key(
        self,
        organization_id: str,
        reference: str,
        *,
        consumer: uuid.UUID | None,
        host: str,
        app_id: str,
        task_id: uuid.UUID | None = None,
    ) -> providers.Material:
        """Return the material of a provider key for one consumer.

        A ``github_app`` binding signs with a private key that another
        binding holds (plan 9.8). Only imbi-api reads that key: no
        runner, executor, or model gets it, so no grant applies. The key
        binding must pass :meth:`check_provider_key`, be enabled, and
        list the requesting binding (``consumer``) in its
        ``provider_key_usage``.

        Raises:
            BrokerError: The binding is not a key for this consumer,
                host, and App, or the provider failed.

        """
        parsed = parse_reference(reference)
        binding = _check_binding(
            await self.check_provider_key(
                organization_id, reference, host=host, app_id=app_id
            ),
            parsed,
        )
        if consumer is None or str(consumer) not in binding[
            'provider_key_usage'
        ].get('consumers', []):
            raise providers.BrokerError(
                'secret_access_denied', 'provider_key_consumer'
            )
        return await self._resolve_for_imbi(
            organization_id,
            binding,
            parsed,
            purpose='provider_key',
            reason='provider_key',
            actor='system',
            task_id=task_id,
        )

    async def mcp_credential(
        self,
        organization_id: str,
        reference: str,
        server: McpServerTarget,
        *,
        actor: str = 'system',
    ) -> providers.Material:
        """Return the material of an MCP server's credential.

        The assistant and the Slack bot connect to the MCP servers of an
        organization with this value. The binding must be in the
        organization, be enabled, not be dynamic, and list the server in
        its ``mcp_server_usage`` with the server's current ``url`` and
        ``token_url``. Only a principal with ``secret_binding:write``
        sets that list, so an admin of MCP servers alone cannot send a
        secret to a server of their choice, or move a listed server.

        Raises:
            BrokerError: The binding does not allow the server, or the
                provider failed.

        """
        parsed = parse_reference(reference)
        denied = audit.Event(
            organization_id=organization_id,
            type='secret_resolution_denied',
            result='denied',
            actor=actor,
            purpose=MCP_PURPOSE,
        )
        try:
            async with self._pool.connection() as conn:
                binding = _check_binding(
                    await _fetch_one(
                        conn,
                        'SELECT * FROM secrets.bindings'
                        ' WHERE organization_id = %s AND reference = %s',
                        (organization_id, parsed.binding),
                    ),
                    parsed,
                )
            denied = denied.model_copy(
                update={'binding_id': str(binding['id'])}
            )
            _check_mcp_usage(binding, server)
        except providers.BrokerError as err:
            await self._record_event(
                denied.model_copy(update={'reason': err.reason or err.code})
            )
            raise
        material = await self._resolve_for_imbi(
            organization_id,
            binding,
            parsed,
            purpose=MCP_PURPOSE,
            reason='mcp_server',
            actor=actor,
            denied=denied,
        )
        # As a task resolution: a binding with a field list gives only
        # those fields.
        filter_fields(material, binding, parsed.field)
        return material

    async def _resolve_for_imbi(
        self,
        organization_id: str,
        binding: Row,
        parsed: Reference,
        *,
        purpose: str,
        reason: str,
        actor: str,
        task_id: uuid.UUID | None = None,
        denied: audit.Event | None = None,
    ) -> providers.Material:
        """Resolve a binding that only imbi-api reads (a provider key,
        an MCP server credential), with its audit event. With
        ``denied``, a disabled provider records that denial event.

        Raises:
            BrokerError: The provider is disabled or failed.

        """
        try:
            async with self._pool.connection() as conn:
                provider = _check_provider(
                    await _fetch_one(
                        conn,
                        'SELECT * FROM secrets.providers'
                        ' WHERE id = %s AND organization_id = %s',
                        (binding['provider_id'], organization_id),
                    ),
                    binding,
                )
        except providers.BrokerError as err:
            if denied is not None:
                await self._record_event(
                    denied.model_copy(
                        update={'reason': err.reason or err.code}
                    )
                )
            raise
        event = audit.Event(
            organization_id=organization_id,
            type='secret_materialized',
            actor=actor,
            reason=reason,
            task_id='' if task_id is None else str(task_id),
            provider_id=str(provider['id']),
            binding_id=str(binding['id']),
            purpose=purpose,
        )
        try:
            material = await providers.get(provider['type']).resolve(
                provider['config'],
                binding['locator'],
                parsed.field,
                providers.ResolveContext(
                    organization_id=organization_id,
                    task_id=task_id or uuid.UUID(int=0),
                    project_ids=(),
                    purpose=purpose,
                    ttl_seconds=MAX_TTL_SECONDS,
                    credential_class=binding['credential_class'],
                ),
            )
        except providers.BrokerError as err:
            await self._record_event(
                event.model_copy(
                    update={'result': 'failed', 'reason': err.reason}
                )
            )
            raise
        await self._record_event(event)
        return material

    @contextlib.asynccontextmanager
    async def workflow_secret(
        self,
        context: WorkflowContext,
        reference: str,
        purpose: str,
        host: str,
        max_ttl_seconds: int,
    ) -> abc.AsyncGenerator[HeaderSecret]:
        """Resolve the secret of an HTTP request step for one request
        to ``host``, and revoke its provider lease when it ends.

        Exactly one enabled grant that names the workflow must allow
        the binding, the purpose, ``http_header`` delivery, and the
        project of the step, and the binding must list ``host`` in
        ``allowed_hosts`` (as :func:`evaluate`). The secret lives for
        the least of ``max_ttl_seconds`` and the maximum TTL of the
        binding and of the grant. There is no resolution row: the
        audit events name the workflow, the run, and the node key. A
        swarm purpose is for a task of a swarm run only.

        Raises:
            BrokerError: The request is denied, the value is not one
                string (``secret_field_not_allowed``), or the provider
                failed.

        """
        event = audit.Event(
            organization_id=context.organization_id,
            type='secret_materialized',
            actor=f'workflow:{context.workflow_id}',
            reason='workflow_http',
            project_id=','.join(context.project_ids),
            purpose=purpose,
            delivery_mode=HTTP_HEADER,
            workflow_id=context.workflow_id,
            workflow_run_id=str(context.run_id),
            node_key=context.node_key,
        )
        try:
            if purpose in SWARM_PURPOSES:
                raise providers.BrokerError(
                    'secret_access_denied', 'swarm_purpose_not_allowed'
                )
            parsed = parse_reference(reference)
            async with self._pool.connection() as conn:
                decision = await evaluate(
                    conn,
                    context.organization_id,
                    None,
                    context.project_ids,
                    parsed,
                    purpose,
                    HTTP_HEADER,
                    1,
                    host,
                    workflow_id=context.workflow_id,
                )
        except providers.BrokerError as err:
            await self._record_event(
                event.model_copy(
                    update={
                        'type': 'secret_resolution_denied',
                        'result': 'denied',
                        'reason': err.reason,
                    }
                )
            )
            raise
        event = event.model_copy(
            update={
                'binding_id': str(decision.binding['id']),
                'provider_id': str(decision.provider['id']),
                'grant_id': str(decision.grant['id']),
            }
        )
        ttl_seconds = min(
            max_ttl_seconds,
            decision.binding['max_ttl_seconds'],
            decision.grant['max_ttl_seconds'],
        )
        plugin = providers.get(decision.provider['type'])
        config = decision.provider['config']
        try:
            material = await plugin.resolve(
                config,
                decision.binding['locator'],
                parsed.field,
                providers.ResolveContext(
                    organization_id=context.organization_id,
                    task_id=uuid.UUID(int=0),
                    project_ids=context.project_ids,
                    purpose=purpose,
                    ttl_seconds=ttl_seconds,
                    credential_class=decision.binding['credential_class'],
                    binding_id=decision.binding['id'],
                ),
            )
        except providers.BrokerError as err:
            await self._record_event(
                event.model_copy(
                    update={'result': 'failed', 'reason': err.reason}
                )
            )
            raise
        except Exception as exc:  # noqa: BLE001 - translated below
            # The type only: a provider message could hold a value.
            LOGGER.error(
                'Provider %s failed: %s',
                decision.provider['type'],
                type(exc).__name__,
            )
            await self._record_event(
                event.model_copy(
                    update={'result': 'failed', 'reason': 'provider_error'}
                )
            )
            raise providers.BrokerError(
                'secret_materialization_failed', 'provider_error'
            ) from None
        try:
            try:
                filter_fields(material, decision.binding, parsed.field)
                _check_header_value(material, parsed.field)
            except providers.BrokerError as err:
                await self._record_event(
                    event.model_copy(
                        update={'result': 'failed', 'reason': err.reason}
                    )
                )
                raise
            await self._record_event(event)
            yield HeaderSecret(material.value, ttl_seconds)
        finally:
            await self._revoke_lease(plugin, config, material, event)

    async def _revoke_lease(
        self,
        plugin: providers.Provider,
        config: dict[str, typing.Any],
        material: providers.Material,
        event: audit.Event,
    ) -> None:
        """Revoke the provider lease of a secret with no resolution
        row, with a new audit event made from ``event``. A revocation
        that takes longer than :data:`REVOKE_TIMEOUT` failed; an audit
        write that takes longer is logged and dropped. Never raises."""
        if material.lease_id is None or not material.revocable:
            return
        outcome: dict[str, str] = {'type': 'secret_lease_revoked'}
        try:
            async with asyncio.timeout(REVOKE_TIMEOUT):
                await plugin.revoke(config, material.lease_id)
        except Exception as exc:  # noqa: BLE001 - recorded, not raised
            LOGGER.error('Lease revocation failed: %s', type(exc).__name__)
            outcome = {
                'type': 'secret_lease_revocation_failed',
                'result': 'failed',
            }
        try:
            async with asyncio.timeout(REVOKE_TIMEOUT):
                await self._record_event(
                    audit.Event.model_validate(
                        event.model_dump(exclude={'event_id', 'at'}) | outcome
                    )
                )
        except TimeoutError:
            LOGGER.error(
                'Secret audit event %s not saved: TimeoutError',
                outcome['type'],
            )

    async def get(self, resolution_id: uuid.UUID) -> Row | None:
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                'SELECT * FROM secrets.resolutions WHERE id = %s',
                (resolution_id,),
            )


async def _release_events(conn: Conn, released: list[Row]) -> list[TaskEvent]:
    """Write the events of released rows, in task order.

    Each task event locks its task row; one order for every caller
    keeps two sweeps from a deadlock.
    """
    task_events: list[TaskEvent] = []
    for row in sorted(released, key=lambda r: (r['task_id'], r['id'])):
        task_events += await _write(
            conn, 'secret_resolution_released', row, actor='system'
        )
    return task_events


async def _still_usable(conn: Conn, row: Row) -> bool:
    """Lock a resolution, its task, and its runner, in this order; say
    whether the resolution may still give material.

    ``runner_id`` is ``TEXT`` here and a ``UUID`` in ``harness``. It is
    parsed here, so the query uses the primary key index. A value that
    is not a UUID names no runner.
    """
    cur = await conn.execute(
        'SELECT state FROM secrets.resolutions WHERE id = %s FOR UPDATE',
        (row['id'],),
    )
    resolution = await cur.fetchone()
    cur = await conn.execute(
        'SELECT status, assignee_kind, agent_id, period_started_at'
        ' FROM tickets.tickets WHERE id = %s FOR SHARE',
        (row['task_id'],),
    )
    task = await cur.fetchone()
    try:
        runner_id = uuid.UUID(str(row['runner_id']))
    except ValueError:
        return False
    cur = await conn.execute(
        'SELECT state FROM harness.runners WHERE id = %s FOR SHARE',
        (runner_id,),
    )
    runner = await cur.fetchone()
    return (
        resolution is not None
        and resolution[0] == 'active'
        and task is not None
        and task[0] != 'closed'
        # A ticket that went to a person or to another agent has no
        # use for this resolution.
        and task[1] == 'agent'
        and task[2] == row['agent_id']
        # A handoff away and back to the agent started a new period.
        and row['period_started_at'] in (None, task[3] or _NO_PERIOD)
        # The projects can change while the provider call runs.
        and await _task_project_ids(
            conn, row['organization_id'], row['task_id']
        )
        == set(row['project_ids'])
        and runner is not None
        and runner[0] in ('idle', 'busy')
    )


def _created(row: Row, handle: str) -> Created:
    return Created(
        resolution_id=row['id'],
        handle=handle,
        state=row['state'],
        expires_at=row['expires_at'],
        delivery_mode=row['delivery_mode'],
        delivery_target=row['delivery_target'],
    )
