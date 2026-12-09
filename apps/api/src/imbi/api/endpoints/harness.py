"""Runner pool, runner, and agent token routes (ADR 0022).

- **Pools** (``/harness/pools``): only platform administrators
  (``is_admin``) manage them. This is not a permission, because an
  organization administrator can grant a permission to a role. A holder
  of ``harness_pool:read`` sees the pools that serve an organization
  that they are a member of, and only the runners and chains of that
  organization.
- **Runners** (``/harness/runners``): a runner registers with its pool
  credential (the client credential of the pool's service account),
  then heartbeats, claims, and finishes with its runner credential.
- **Tickets** (``/harness/tickets``): the routes that a runner calls with
  an agent token for a task of its chain: read events, make a child
  task, and check a tool rate limit.
- **Secrets** (plan 9.3): the runner asks for a resolution with an
  agent token (``/harness/secret-resolutions``); the executor
  materializes and releases it with its executor credential
  (``/harness/executor/...``). The organization, agent, project, task,
  and runner come from the token, the chain, and the task, never from
  the request body.
- **Egress** (``/harness/egress-destinations``, ``/harness/egress-sync``):
  the internal hosts that runner pods may reach. Platform
  administrators manage them; the egress sync reads them and reports
  the generations whose ClusterNetworkPolicy exists. A claim gives the
  pod of a chain the global destinations and those of its root agent.
"""

import asyncio
import base64
import binascii
import collections
import dataclasses
import datetime
import decimal
import json
import logging
import typing
import uuid

import fastapi
import pydantic
from fastapi import responses

from imbi.api import agent_tools, harness, secret_broker, tickets
from imbi.api import settings as api_settings
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints import _helpers
from imbi.api.endpoints import agents as agents_api
from imbi.api.endpoints import auth as auth_endpoints
from imbi.api.endpoints import secret_broker as secrets_api
from imbi.api.endpoints import tickets as tasks_api
from imbi.api.harness import auth as harness_auth
from imbi.api.harness import egress as harness_egress
from imbi.api.harness import platform, tokens
from imbi.api.harness import store as harness_store
from imbi.api.middleware import rate_limit
from imbi.api.secret_broker import broker, providers
from imbi.api.secret_broker import store as secret_store
from imbi.api.tickets import custom_fields
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, models
from imbi.common.llm import resolve as llm_resolve
from imbi.common.prompts import rendering
from imbi.common.prompts import resolve as prompt_resolve
from imbi.common.workflows.registry import agent as agent_step

LOGGER = logging.getLogger(__name__)

#: The longest wait of a claim long poll, in seconds.
MAX_CLAIM_WAIT_SECONDS = 20
#: How often a long poll looks for a task again.
CLAIM_POLL_SECONDS = 1.0

_POOL_NAME_PATTERN = r'^[a-z0-9][a-z0-9-]*$'
#: The project link that names the repository the runner clones.
_REPOSITORY_LINK = 'github-repository'


# --- Schemas -----------------------------------------------------------


_EXCLUSIVE = (
    'Claim only agents that require at least one label, all of them in '
    'the pool labels. An agent that requires no label never runs here.'
)


class PoolCreate(pydantic.BaseModel):
    name: str = pydantic.Field(
        min_length=1,
        max_length=63,
        pattern=_POOL_NAME_PATTERN,
        description='The name of the Kubernetes Deployment of the pool.',
    )
    description: str | None = None
    labels: list[models.RunnerLabel] = []
    organizations: list[str] = pydantic.Field(
        default=[],
        description='Organization slugs. Empty means all organizations.',
    )
    service_account: str = pydantic.Field(
        min_length=1,
        description=(
            'The slug of the service account whose client credential '
            'registers runners of the pool.'
        ),
    )
    exclusive: bool = pydantic.Field(
        default=False,
        description=_EXCLUSIVE,
    )


class PoolUpdate(pydantic.BaseModel):
    description: str | None = None
    labels: list[models.RunnerLabel] | None = None
    organizations: list[str] | None = None
    service_account: str | None = pydantic.Field(default=None, min_length=1)
    exclusive: bool | None = pydantic.Field(
        default=None, description=_EXCLUSIVE
    )


class RunnerChain(pydantic.BaseModel):
    """The chain that a runner holds."""

    root_task_id: uuid.UUID
    short_id: str | None = None
    organization_slug: str | None = None
    attempt: int
    state: harness_store.ChainState
    #: Why the fencers failed, for a ``stuck`` chain.
    fence_error: str | None = None
    #: The egress destinations that the pod of the chain has.
    egress: list[harness_egress.Grant] = []


class RunnerResponse(pydantic.BaseModel):
    id: uuid.UUID
    instance: str | None = None
    labels: list[str]
    state: harness_store.RunnerState
    image_version: str | None = None
    registered_at: datetime.datetime
    last_heartbeat: datetime.datetime
    lease_expires_at: datetime.datetime
    #: ``None`` when the runner holds no chain, or a chain of an
    #: organization that the caller cannot see.
    chain: RunnerChain | None = None


class PoolResponse(pydantic.BaseModel):
    name: str
    description: str | None = None
    labels: list[str]
    #: Only agents that require at least one label, all in ``labels``.
    exclusive: bool = False
    #: The slugs of the allowlist. Empty means all organizations. A
    #: caller who is not a platform administrator sees only the
    #: organization that they asked for.
    organizations: list[str]
    #: Shown only to platform administrators.
    service_account: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    #: The runners that are not offline.
    runners: list[RunnerResponse] = []


class RunnerRegister(pydantic.BaseModel):
    pool: str = pydantic.Field(min_length=1)
    instance: str | None = pydantic.Field(
        default=None, max_length=253, description='The pod name.'
    )
    image_version: str | None = pydantic.Field(default=None, max_length=200)


class RunnerRegistered(pydantic.BaseModel):
    runner_id: uuid.UUID
    #: Heartbeat, claim, and finish. Shown only here.
    runner_token: str
    #: For the executor's secret routes only. Shown only here.
    executor_token: str
    labels: list[str]
    lease_seconds: int
    lease_expires_at: datetime.datetime


class ApiToken(pydantic.BaseModel):
    """An agent API token (harness plan P7): the Imbi API with the
    agent's roles, for one lease."""

    token: str
    expires_at: datetime.datetime


class RunnerHeartbeat(pydantic.BaseModel):
    #: The short ids of the open tasks that the runner runs: each gets
    #: a new agent API token.
    tasks: list[str] = pydantic.Field(default=[], max_length=100)


class RunnerLease(pydantic.BaseModel):
    state: harness_store.RunnerState
    chain_id: uuid.UUID | None = None
    lease_seconds: int
    lease_expires_at: datetime.datetime
    #: A new agent API token for each task of the request that is open
    #: in the runner's chain, by short id.
    api_tokens: dict[str, ApiToken] = {}


class BundlePrompt(pydantic.BaseModel):
    """The pinned prompt version of a task, rendered."""

    #: ``namespace/slug@n``.
    ref: str
    system: str
    messages: list[models.PromptMessage] = []
    #: ``AIModel.slug`` and the model id of the version.
    model: str | None = None
    model_id: str | None = None
    params: models.PromptParams = pydantic.Field(
        default_factory=models.PromptParams
    )


class BundleModel(pydantic.BaseModel):
    """The catalog model of a task, resolved at claim (ADR 0022
    amendment)."""

    #: ``AIModel.slug``.
    slug: str
    #: The provider model id that the runner sends.
    model_id: str
    #: The level that named the model: ``explicit`` (the prompt
    #: version), ``team``, or ``org``.
    source: llm_resolve.Source


class BundleRepository(pydantic.BaseModel):
    """A repository of the task's project."""

    host: str
    #: ``owner/name``.
    name: str
    url: str


class BundleSubagent(pydantic.BaseModel):
    """An agent that the task's agent can make child tasks for."""

    agent_id: str
    #: The agent's slug now: ``create_child_task`` names it. ``None``
    #: when the agent is gone.
    slug: str | None = None
    instructions: str = ''


class IdentityBundle(pydantic.BaseModel):
    """The pinned identity of a task's agent. Holds no secret."""

    agent_id: str
    agent_slug: str | None = None
    agent_version: int
    #: The pinned agent version snapshot (see ``AgentVersion``).
    snapshot: dict[str, typing.Any]
    prompt_ref: str | None = None
    prompt_version: int | None = None
    #: The pinned prompt version, rendered. ``None`` when the agent has
    #: no prompt, or when it did not render (see ``prompt_error``).
    prompt: BundlePrompt | None = None
    prompt_error: str | None = None
    #: The model of the task. ``None`` only from an older imbi-api.
    model: BundleModel | None = None
    #: The organization configuration version that the task pinned.
    #: ``None``: the organization had none, so the defaults apply.
    platform_config_version: int | None = None
    #: The organization configuration with the agent's settings
    #: applied. Each plugin has its marketplace URL and commit.
    config: platform.MergedConfig | None = None
    #: The repository of the task's project: its ``github-repository``
    #: link on the host of the agent's GitHub App provider, as the
    #: ``github_app`` provider reads it. Empty when the task has no
    #: project or the project has no such link.
    repositories: list[BundleRepository] = []
    #: The host of the agent's GitHub App provider. ``None`` when the
    #: agent has no ``github_app`` binding. A swarm planner, which has no
    #: project, reads GitHub on this host.
    github_host: str | None = None
    #: The GitHub App binding reference of each marketplace (by slug)
    #: that has one. The runner clones the plugins of such a
    #: marketplace with it instead of the agent's binding.
    marketplace_bindings: dict[str, str] = {}
    #: The subagents of the pinned agent version, with their slugs.
    subagents: list[BundleSubagent] = []


class Claim(pydantic.BaseModel):
    chain_id: uuid.UUID
    attempt: int
    organization_slug: str
    task: tasks_api.AgentTaskResponse
    bundle: IdentityBundle
    #: For the harness routes of the tasks of this chain only.
    agent_token: str
    agent_token_expires_at: datetime.datetime
    #: For the Imbi API with the agent's roles (P7), one lease; the
    #: runner heartbeat renews it. ``None`` with ``api_token_error``
    #: when Imbi does not mint it.
    api_token: str | None = None
    api_token_expires_at: datetime.datetime | None = None
    #: ``service_account_in_other_organizations``: the agent's service
    #: account is a member of another organization too, so its roles
    #: there would apply (the organization comes only from the token).
    api_token_error: str | None = None
    #: The egress destinations that the pod of the chain may reach:
    #: the global ones and the root agent's, each at a generation whose
    #: policy exists. The runner labels its pod with them. Every claim
    #: of a chain gets the list of its root claim.
    egress: list[harness_egress.Grant] = []
    #: For the egress proxy (egress proxy plan 5.1): a JWT with the host
    #: names and the TCP CIDRs of ``egress``. Set only when Imbi has the
    #: proxy key, the claim sent ``pod``, and a grant has host names or
    #: TCP CIDRs.
    proxy_token: str | None = None


class RunnerFinished(pydantic.BaseModel):
    #: The state of the chain after the finish: ``done``, or
    #: ``fencing`` when a task of it is still open.
    chain_state: harness_store.ChainState | None = None


class AttachedProject(pydantic.BaseModel):
    project_id: str
    project_slug: str
    #: What the agent may request for the task's projects after the
    #: change.
    secrets: list[platform.SecretReference] = []


#: The largest history, in UTF-8 bytes of entry text.
MAX_HISTORY_BYTES = 64 * 1024


class HistoryEntry(pydantic.BaseModel):
    """One part of the history of a ticket."""

    kind: typing.Literal[
        'comment',
        'request',
        'handoff',
        'reopen',
        'child',
        'prerequisite',
        'result',
    ]
    at: datetime.datetime
    #: Who wrote a comment, resolved a request, or handed off. For a
    #: ``result`` (the last message of an earlier session), the agent.
    actor: str | None = None
    text: str
    #: The text came from a webhook payload: it is untrusted.
    webhook: bool = False


class TicketHistory(pydantic.BaseModel):
    #: Oldest first.
    entries: list[HistoryEntry]
    #: The number of older entries left out to fit the byte limit.
    cut: int = 0


class ChildTaskCreate(pydantic.BaseModel):
    agent_slug: str = pydantic.Field(min_length=1)
    agent_id: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The id of the child agent. When set, it names the '
        'agent instead of ``agent_slug``, so a rename of the agent '
        'while the parent runs does not break the call.',
    )
    title: str = pydantic.Field(min_length=1)
    description: str = pydantic.Field(
        min_length=1, description='The instruction for the agent.'
    )
    budget: decimal.Decimal | None = pydantic.Field(
        default=None,
        ge=0,
        max_digits=14,
        decimal_places=6,
        description="USD. At most the child agent's task_budget.",
    )
    idempotency_key: str | None = pydantic.Field(
        default=None, min_length=1, max_length=200
    )
    custom_fields: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict[str, typing.Any],
        description='The values of the custom fields of the child. The '
        'child also gets the values of the parent for the fields that '
        'its blueprints declare; a value here wins.',
    )
    output_fields: list[agent_step.OutputField] = pydantic.Field(
        default_factory=list[agent_step.OutputField],
        max_length=agent_step.MAX_FIELDS,
        description='The structured output that the child must return, '
        'as the ``output_fields`` of a workflow agent step. The harness '
        'gives it to the parent in the ``output`` of the result.',
    )

    @pydantic.field_validator('output_fields')
    @classmethod
    def _check_output_fields(
        cls, fields: list[agent_step.OutputField]
    ) -> list[agent_step.OutputField]:
        return agent_step.check_output_fields(fields)


class ToolCallCheck(pydantic.BaseModel):
    tool_key: models.AgentToolKey


class ToolCallVerdict(pydantic.BaseModel):
    allowed: bool
    #: ``tool_not_configured`` or ``rate_limited`` when not allowed.
    reason: str | None = None
    count: int | None = None
    limit: int | None = None
    per: typing.Literal['minute', 'hour', 'day'] | None = None
    window_start: datetime.datetime | None = None


class SecretDelivery(pydantic.BaseModel):
    mode: secrets_api.DeliveryMode
    #: An environment name, a file name, or a descriptor number; none
    #: for ``stdin``.
    target: str | None = pydantic.Field(default=None, max_length=128)


class SecretResolutionCreate(pydantic.BaseModel):
    short_id: str = pydantic.Field(
        min_length=1, description='The task of the chain that needs it.'
    )
    reference: str = pydantic.Field(
        min_length=1,
        max_length=512,
        description='secret://<scope>/<path>[#<field>]',
    )
    purpose: secrets_api.Purpose
    ttl_seconds: secrets_api.Ttl = 300
    delivery: SecretDelivery
    repository: str | None = pydantic.Field(
        default=None,
        pattern=r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$',
        description=(
            'The owner/name repository that a marketplace_fetch token is '
            'for. It must be in the repositories of the binding. For the '
            'swarm planner (swarm_read), a repository of the owner whose '
            'installation the token is for.'
        ),
    )


class SecretResolutionCreated(pydantic.BaseModel):
    resolution_id: uuid.UUID
    #: For the executor only. The runner never gives it to the model.
    handle: str
    state: str
    expires_at: datetime.datetime
    delivery: SecretDelivery


class SecretMaterializationCreate(pydantic.BaseModel):
    """The handle and the context of the resolution. The context must
    be the context of the resolution."""

    handle: pydantic.SecretStr = pydantic.Field(max_length=128)
    #: New for each call: a repeat is refused.
    nonce: pydantic.SecretStr = pydantic.Field(min_length=16, max_length=128)
    task_id: uuid.UUID
    agent_id: str = pydantic.Field(min_length=1)
    purpose: secrets_api.Purpose


class SecretMaterialization(pydantic.BaseModel):
    resolution_id: uuid.UUID
    encoding: typing.Literal['utf8', 'base64']
    material: str
    delivery: SecretDelivery
    resolution_expires_at: datetime.datetime
    credential_expires_at: datetime.datetime | None = None
    #: An OAuth access token: send it in ``Authorization: Bearer``.
    bearer: bool = False
    #: The JSON members of the secret, each for its own environment
    #: name (environment delivery without a ``#field`` only).
    members: dict[str, str] = {}


class SecretResolutionReleased(pydantic.BaseModel):
    resolution_id: uuid.UUID
    state: str
    #: ``failed`` stays visible, and the sweep tries it again.
    revocation_state: str


# --- Graph queries -----------------------------------------------------

_AGENTS_QUERY: typing.LiteralString = """
MATCH (a:Agent)
RETURN a.id AS id, a.slug AS slug, a.enabled AS enabled,
       a.settings AS settings, a.subagents AS subagents
"""

_AGENT_QUERY: typing.LiteralString = """
MATCH (a:Agent {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN a
"""

_AGENT_BY_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN a
"""

_AGENT_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
RETURN a.slug AS slug
"""

_AGENT_TEAM_QUERY: typing.LiteralString = """
MATCH (:Agent {{id: {id}}})-[:OWNED_BY]->(t:Team)
RETURN t.id AS id
"""

_VERSION_QUERY: typing.LiteralString = """
MATCH (v:AgentVersion {{agent_id: {id}, n: {n}}})
RETURN v.snapshot AS snapshot
"""

_ORGS_BY_ID_QUERY: typing.LiteralString = """
MATCH (o:Organization) WHERE o.id IN {ids}
RETURN o.id AS id, o.slug AS slug
"""

_ORGS_BY_SLUG_QUERY: typing.LiteralString = """
MATCH (o:Organization) WHERE o.slug IN {slugs}
RETURN o.id AS id, o.slug AS slug
"""


def _settings(raw: typing.Any) -> models.AgentSettings:
    if isinstance(raw, str):
        return models.AgentSettings.model_validate_json(raw)
    return models.AgentSettings.model_validate(raw or {})


@dataclasses.dataclass(frozen=True)
class _AgentNode:
    """An agent as it is now."""

    slug: str | None
    enabled: bool
    settings: models.AgentSettings
    subagents: list[models.AgentSubagent]


async def _agent_nodes(db: graph.Graph) -> dict[str, _AgentNode]:
    """Every agent now, by id."""
    # ponytail: one read of all agents per tree walk; walk by level
    # with a query per level when the agent count grows.
    return {
        str(graph.parse_agtype(r['id'])): _AgentNode(
            slug=graph.parse_agtype(r['slug']),
            enabled=graph.parse_agtype(r['enabled']) is not False,
            settings=_settings(graph.parse_agtype(r['settings'])),
            subagents=agents_api.stored_subagents(
                graph.parse_agtype(r['subagents'])
            ),
        )
        for r in await db.execute(
            _AGENTS_QUERY,
            {},
            ['id', 'slug', 'enabled', 'settings', 'subagents'],
        )
    }


def _subagent_tree(
    root: str,
    first: list[models.AgentSubagent],
    nodes: dict[str, _AgentNode],
) -> list[tuple[models.AgentSubagent, _AgentNode | None]]:
    """The agents that ``first`` reaches, breadth first, each one time.

    The subagents of a subagent fold into the list: the root agent can
    delegate to all of them, and the depth cap stays at 2. Below
    ``first``, the walk reads the current subagents of each agent, as
    ``create_child_task`` reads the current agent. The walk does not go
    through an agent that is disabled or gone. Cycles are allowed. A
    cycle back to ``root`` lists it, but does not walk its current
    subagents: the caller has the root configuration that it pinned.
    """
    seen: set[str] = set()
    tree: list[tuple[models.AgentSubagent, _AgentNode | None]] = []
    queue = collections.deque(first)
    while queue:
        entry = queue.popleft()
        if entry.agent_id in seen:
            continue
        seen.add(entry.agent_id)
        node = nodes.get(entry.agent_id)
        tree.append((entry, node))
        if node is not None and node.enabled and entry.agent_id != root:
            queue.extend(node.subagents)
    return tree


def _tree_union(
    root: str,
    own: list[str],
    first: list[models.AgentSubagent],
    nodes: dict[str, _AgentNode],
    pick: typing.Callable[[models.AgentSettings], list[str]],
) -> list[str]:
    """``own`` and ``pick`` of each enabled agent in the subagent tree,
    each value one time, in order. ``own`` stands for ``root``, also
    when a cycle comes back to it."""
    values = dict.fromkeys(own)
    for entry, node in _subagent_tree(root, first, nodes):
        if node is not None and node.enabled and entry.agent_id != root:
            values.update(dict.fromkeys(pick(node.settings)))
    return list(values)


async def eligible_agents(
    db: graph.Graph,
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Return the enabled agents with their required labels, and the
    ``max_concurrent_tasks`` of those that have one.

    The labels of an agent include the labels of each enabled agent in
    its subagent tree: the runner of the chain must also run the child
    tasks. The claim compares the labels with the labels of the
    runner's pool in its transaction.
    """
    # ponytail: reads every agent per claim; filter by the pool's
    # organizations in the query when the agent count grows.
    nodes = await _agent_nodes(db)
    agents: dict[str, list[str]] = {}
    limits: dict[str, int] = {}
    for agent_id, node in nodes.items():
        if not node.enabled:
            continue
        agents[agent_id] = _tree_union(
            agent_id,
            node.settings.required_labels,
            node.subagents,
            nodes,
            lambda s: s.required_labels,
        )
        if node.settings.max_concurrent_tasks is not None:
            limits[agent_id] = node.settings.max_concurrent_tasks
    return agents, limits


async def organization_slugs(
    db: graph.Graph, ids: list[str]
) -> dict[str, str]:
    if not ids:
        return {}
    records = await db.execute(_ORGS_BY_ID_QUERY, {'ids': ids}, ['id', 'slug'])
    return {
        str(graph.parse_agtype(r['id'])): str(graph.parse_agtype(r['slug']))
        for r in records
    }


async def _org_ids(db: graph.Graph, slugs: list[str]) -> list[str]:
    """Return the ids of organization slugs, or raise 422."""
    if not slugs:
        return []
    records = await db.execute(
        _ORGS_BY_SLUG_QUERY, {'slugs': slugs}, ['id', 'slug']
    )
    found: dict[str, str] = {}
    for r in records:
        slug = str(graph.parse_agtype(r['slug']))
        found[slug] = organizations.organization_id(
            graph.parse_agtype(r['id']), slug
        )
    missing = sorted(set(slugs) - set(found))
    if missing:
        raise _unprocessable(f'Unknown organizations: {", ".join(missing)}')
    return sorted({found[slug] for slug in slugs})


async def _service_account_id(db: graph.Graph, slug: str) -> str:
    """Return the immutable id of a service account, or raise 422."""
    accounts = await db.match(models.ServiceAccount, {'slug': slug})
    if not accounts:
        raise _unprocessable(f'Service account {slug!r} not found')
    return accounts[0].id


async def _bundle(
    db: graph.Graph, task: dict[str, typing.Any]
) -> IdentityBundle:
    """Return the identity bundle of the pinned agent version of a task."""
    records = await db.execute(
        _VERSION_QUERY,
        {'id': task['agent_id'], 'n': task['agent_version']},
        ['snapshot'],
    )
    raw: typing.Any = (
        graph.parse_agtype(records[0]['snapshot']) if records else None
    )
    snapshot: dict[str, typing.Any] = (
        json.loads(raw) if isinstance(raw, str) else raw or {}
    )
    # The runner and the tool call check read the tool map from here.
    snapshot['tools'] = agent_tools.with_default_tools(
        snapshot.get('tools') or {}
    )
    slug = snapshot.get('slug')
    if slug is None:
        records = await db.execute(
            _AGENT_SLUG_QUERY, {'id': task['agent_id']}, ['slug']
        )
        slug = graph.parse_agtype(records[0]['slug']) if records else None
    return IdentityBundle(
        agent_id=task['agent_id'],
        agent_slug=slug,
        agent_version=task['agent_version'],
        snapshot=snapshot,
        prompt_ref=snapshot.get('prompt_ref'),
        prompt_version=task['prompt_version'],
    )


def _subagents(
    root: str, snapshot: dict[str, typing.Any], nodes: dict[str, _AgentNode]
) -> list[BundleSubagent]:
    """The subagent tree of a version snapshot of agent ``root``, with
    the slugs."""
    first = agents_api.stored_subagents(snapshot.get('subagents'))
    return [
        BundleSubagent(
            agent_id=entry.agent_id,
            slug=node.slug if node else None,
            instructions=entry.instructions,
        )
        for entry, node in _subagent_tree(root, first, nodes)
    ]


def _subagent_slugs(tree: list[BundleSubagent]) -> str:
    """The slugs of a subagent tree, for an error message."""
    return ', '.join(sorted(s.slug for s in tree if s.slug)) or 'none'


async def _rendered_prompt(
    db: graph.Graph,
    task: dict[str, typing.Any],
    bundle: IdentityBundle,
    org_slug: str,
) -> tuple[BundlePrompt | None, str | None]:
    """Render the pinned prompt version; return it or the error.

    The template gets the variables that it declares among
    ``organization``, ``agent``, ``task``, and ``project_slug`` (slugs and
    the short id). ``project_slug`` has the slugs of all projects of the
    task, comma separated.
    """
    if bundle.prompt_ref is None or bundle.prompt_version is None:
        return None, None
    try:
        namespace, slug, _label = prompt_resolve.parse_ref(bundle.prompt_ref)
        prompt, _latest = await prompt_resolve.fetch_prompt(
            db, namespace, slug, org_id=task['organization_id']
        )
        version = await prompt_resolve.fetch_version(
            db, prompt, bundle.prompt_version
        )
        variables = {
            'organization': org_slug,
            'agent': bundle.agent_slug or '',
            'task': task['short_id'],
            'project_slug': ','.join(
                project['project_slug'] for project in task['projects']
            ),
        }
        rendered = await rendering.render(
            version,
            {
                k: v
                for k, v in variables.items()
                if k in version.variable_schema
            },
            {},
        )
    except (prompt_resolve.PromptError, rendering.RenderError) as err:
        return None, str(err)
    return (
        BundlePrompt(
            ref=f'{namespace}/{slug}@{version.n}',
            system=rendered.system,
            messages=rendered.messages,
            model=version.model,
            model_id=version.model_id,
            params=version.params,
        ),
        None,
    )


async def _github_config(
    store: harness.HarnessStore,
    task: dict[str, typing.Any],
    settings: models.AgentSettings,
) -> dict[str, typing.Any] | None:
    """The configuration of the agent's ``github_app`` provider, or
    ``None`` when the agent has none."""
    if settings.github_app_binding is None:
        return None
    provider = await store.binding_provider(
        task['organization_id'], settings.github_app_binding
    )
    if provider is None or provider['type'] != 'github_app':
        return None
    return provider['config'] or {}


async def _github_host(
    store: harness.HarnessStore,
    task: dict[str, typing.Any],
    settings: models.AgentSettings,
) -> str | None:
    """The host of the agent's ``github_app`` provider, as the provider
    reads it (an empty configuration is github.com)."""
    config = await _github_config(store, task, settings)
    return None if config is None else str(config.get('host', 'github.com'))


async def _repositories(
    db: graph.Graph,
    store: harness.HarnessStore,
    task: dict[str, typing.Any],
    settings: models.AgentSettings,
) -> list[BundleRepository]:
    """Return the repository of each project of the task: only the
    ``github-repository`` link, on the host of the agent's GitHub App
    provider (``github.com`` when the agent has none). A repository that
    two projects share is in the list one time.

    This tells the runner what to clone. It gives no access: the
    ``github_app`` provider limits each token to the repositories that
    the GitHub integration verified, whatever this link says."""
    if not task['projects']:
        return []
    config = await _github_config(store, task, settings) or {}
    found: dict[tuple[str, str], BundleRepository] = {}
    for project in task['projects']:
        url = (
            await _helpers.lookup_project_links(db, project['project_id'])
        ).get(_REPOSITORY_LINK)
        if url is None:
            continue
        try:
            # The provider parses the link: an empty configuration is
            # github.com.
            repository = providers.get('github_app').repository(config, url)
        except providers.BrokerError:
            continue
        if repository is not None and repository not in found:
            found[repository] = BundleRepository(
                host=repository[0], name=repository[1], url=url
            )
    return list(found.values())


async def _secret_references(
    secrets: secret_store.SecretStore,
    task: dict[str, typing.Any],
    project_ids: list[str],
) -> list[platform.SecretReference]:
    """The references that the agent of a task may request when the
    task has ``project_ids``."""
    return [
        platform.SecretReference.model_validate(row)
        for row in await secrets.agent_references(
            task['organization_id'], task['agent_id'], project_ids
        )
    ]


async def _identity(
    db: graph.Graph,
    store: harness.HarnessStore,
    secrets: secret_store.SecretStore,
    task: dict[str, typing.Any],
    org_slug: str,
    attempt: int,
    nodes: dict[str, _AgentNode],
) -> IdentityBundle:
    """Return the full identity bundle of a task (plan section 5.4).

    Everything comes from the pinned versions: the agent version, the
    prompt version, and the organization configuration version. A
    later change to the agent or the organization does not change it.
    ``attempt`` is the chain attempt of the claim; the model pin
    applies only while it is the current attempt.
    """
    bundle = await _bundle(db, task)
    version: int | None = task.get('platform_config_version')
    config = platform.AgentPlatformConfig()
    if version is not None:
        loaded, config = await platform.load(
            store, task['organization_id'], version
        )
        if loaded != version:
            # Never send the defaults as version N: _deliver undoes
            # the claim.
            raise LookupError(
                f'Agent platform configuration version {version} is missing'
            )
    settings = _settings(bundle.snapshot.get('settings'))
    prompt, prompt_error = await _rendered_prompt(db, task, bundle, org_slug)
    try:
        source, model, upstream = await _task_model(db, task, prompt)
    except llm_resolve.ModelUnusable:
        if prompt_error is None:
            raise
        # The render error is the cause: without the prompt there is
        # no prompt model to resolve.
        raise _PromptNotRendered(prompt_error) from None
    await store.pin_model(task['id'], attempt, model.id, model.provider.id)
    if prompt is not None:
        prompt = prompt.model_copy(update={'model_id': model.model_id})
    return bundle.model_copy(
        update={
            'prompt': prompt,
            'prompt_error': prompt_error,
            'model': BundleModel(
                slug=model.slug, model_id=model.model_id, source=source
            ),
            'platform_config_version': version,
            'config': (
                merged := platform.merge(
                    config, settings, bundle.snapshot.get('tools') or {}
                )
            ).model_copy(
                update={
                    'model_upstream': upstream,
                    'plugins': _with_swarm_plugins(
                        task, merged.plugins, config.allowed_marketplaces
                    ),
                    # What the agent may request comes from its grants,
                    # not from a list in the agent (#445).
                    'secrets': await _secret_references(
                        secrets,
                        task,
                        [p['project_id'] for p in task['projects']],
                    ),
                }
            ),
            'repositories': await _repositories(db, store, task, settings),
            'github_host': await _github_host(store, task, settings),
            'marketplace_bindings': await store.marketplace_bindings(
                task['organization_id']
            ),
            # Delegation depth is capped at 2: a child ticket cannot
            # start children, so it gets no subagents. The root gets
            # the full subagent tree instead.
            'subagents': (
                []
                if task['origin_kind'] in ticket_store.CHILD_ORIGIN_KINDS
                else _subagents(bundle.agent_id, bundle.snapshot, nodes)
            ),
        }
    )


class _NoServiceAccount(LookupError):
    """The service account of a claimed task is gone."""


class _PromptNotRendered(ValueError):
    """The pinned prompt did not render, and no model resolves without
    it."""


async def _task_model(
    db: graph.Graph,
    task: dict[str, typing.Any],
    prompt: BundlePrompt | None,
) -> tuple[llm_resolve.Source, models.AIModel, platform.ModelUpstream]:
    """Resolve the model of a task and its upstream: the prompt version,
    then the default of the agent's owner team (of the swarm's owner
    team, the team of a swarm ticket), then the default of the
    organization. There is no environment level: it has no provider key.

    Raises:
        llm_resolve.ModelUnusable: The first level that names a model
            names one that cannot be used, the runner cannot call its
            driver (:func:`platform.upstream`), the base URL of its
            provider is not a public address (``endpoint_refused``, see
            :func:`drivers.check_endpoint`), or no level names a model
            (``not_configured``).

    """
    team_id: str | None = None
    if task['origin_kind'] == ticket_store.SWARM_RUN_ORIGIN:
        team_id = task['team_id']
    else:
        records = await db.execute(
            _AGENT_TEAM_QUERY, {'id': task['agent_id']}, ['id']
        )
        if records:
            team_id = str(graph.parse_agtype(records[0]['id']))
    return await platform.resolve(
        db,
        task['organization_id'],
        model=prompt.model if prompt is not None else None,
        team_id=team_id,
    )


class _EgressTokenTooLarge(ValueError):
    """The proxy token is longer than
    :data:`~imbi.api.harness.tokens.MAX_PROXY_TOKEN_BYTES`."""


#: The actor of the outcome of a task that cannot run.
_SYSTEM = tickets.Actor('system', 'imbi', 'harness')


async def _deliver(
    db: graph.Graph,
    store: harness.HarnessStore,
    secrets: secret_store.SecretStore,
    tasks: tickets.TicketStore,
    runner: dict[str, typing.Any],
    claimed: tuple[dict[str, typing.Any], dict[str, typing.Any]],
    *,
    pinned: bool,
    pod: uuid.UUID | None,
) -> Claim | None:
    """Return the claim response, or undo the claim when it fails.

    A task whose service account is gone can never run, so it closes
    with ``unhandled_no_actor`` and ``None`` is returned: the caller
    claims again. So does a task whose proxy token is too large
    (``exceeded_ceiling``, ``egress_token_too_large``), and a task whose
    model cannot be used (``failed_external``, ``model_<reason>``, see
    :func:`_task_model`), or ``prompt_render_failed`` when the prompt
    did not render and no model resolves without it. Any other error
    undoes the claim and is raised again, so the runner is not left
    busy with a chain that it does not know.
    """
    task, chain = claimed
    outcome: typing.Literal[
        'unhandled_no_actor', 'exceeded_ceiling', 'failed_external'
    ]
    try:
        return await _claim(
            db, store, secrets, runner, task, chain, pinned=pinned, pod=pod
        )
    except _NoServiceAccount:
        outcome, reason = 'unhandled_no_actor', 'service_account_missing'
    except _EgressTokenTooLarge:
        outcome, reason = 'exceeded_ceiling', 'egress_token_too_large'
    except llm_resolve.ModelUnusable as err:
        outcome, reason = 'failed_external', f'model_{err.reason}'
    except _PromptNotRendered as err:
        LOGGER.warning('Prompt of %s did not render: %s', task['id'], err)
        outcome, reason = 'failed_external', 'prompt_render_failed'
    except BaseException:
        await store.release_claim(runner['id'], task, chain, pinned=pinned)
        raise
    try:
        await tasks.set_outcome(
            task['organization_id'],
            task['short_id'],
            outcome,
            reason,
            _SYSTEM,
            attempt=chain['attempt'],
        )
    except ticket_store.AttemptStale:
        # The lease expired and a newer attempt holds the task: this
        # claim cannot close it.
        LOGGER.info(
            'Attempt %s of %s is stale; outcome %s not written',
            chain['attempt'],
            task['id'],
            outcome,
        )
    finally:
        # Also when the outcome write fails: the runner gets no claim.
        await store.release_claim(runner['id'], task, chain, pinned=pinned)
    return None


async def _claim(
    db: graph.Graph,
    store: harness.HarnessStore,
    secrets: secret_store.SecretStore,
    runner: dict[str, typing.Any],
    task: dict[str, typing.Any],
    chain: dict[str, typing.Any],
    *,
    pinned: bool,
    pod: uuid.UUID | None,
) -> Claim:
    """Return the claim response of a task: its bundle, agent token,
    egress allowlist, and proxy token."""
    accounts = await db.match(
        models.ServiceAccount, {'id': task['service_account_id']}
    )
    if not accounts:
        raise _NoServiceAccount(task['short_id'])
    org_slugs = await organization_slugs(db, [task['organization_id']])
    grant = tokens.AgentGrant(
        chain_id=chain['root_ticket_id'],
        attempt=chain['attempt'],
        runner_id=runner['id'],
        organization_id=task['organization_id'],
    )
    token, expires = tokens.mint_agent_token(accounts[0].slug, grant)
    api_token = api_expires = api_token_error = None
    if await _only_in_organization(
        db, accounts[0].slug, task['organization_id']
    ):
        api_token, api_expires = tokens.mint_agent_api_token(
            accounts[0].slug,
            grant,
            organization_slug=org_slugs.get(task['organization_id'], ''),
            agent_id=task['agent_id'],
            task_id=str(task['id']),
            lease_seconds=harness_store.LEASE_SECONDS,
            accountable=_accountable(task),
        )
    else:
        api_token_error = 'service_account_in_other_organizations'
    org_slug = org_slugs.get(task['organization_id'], '')
    # One read of the agents for the egress and the subagents of a root.
    child = task['origin_kind'] in ticket_store.CHILD_ORIGIN_KINDS
    nodes = await _agent_nodes(db) if pinned or not child else {}
    egress = (
        await _root_egress(db, store, task, chain, nodes)
        if pinned
        else [harness_egress.Grant.model_validate(g) for g in chain['egress']]
    )
    return Claim(
        chain_id=chain['root_ticket_id'],
        attempt=chain['attempt'],
        organization_slug=org_slug,
        task=tasks_api.AgentTaskResponse.model_validate(task),
        bundle=await _identity(
            db, store, secrets, task, org_slug, chain['attempt'], nodes
        ),
        agent_token=token,
        agent_token_expires_at=expires,
        api_token=api_token,
        api_token_expires_at=api_expires,
        api_token_error=api_token_error,
        egress=egress,
        proxy_token=_proxy_token(chain, pod, egress),
    )


def _with_swarm_plugins(
    task: dict[str, typing.Any],
    plugins: list[models.AgentPlugin],
    allowed: list[str],
) -> list[models.AgentPlugin]:
    """Add the pinned plugins of a swarm definition (the origin record
    of a swarm ticket, ADR 0029) to the plugins of the agent and the
    organization. A plugin that they have already stays as it is. A
    plugin of a marketplace that is not in ``allowed`` now is left out,
    as for an agent: a run started before an admin removed the
    marketplace does not get it (#1433)."""
    if task['origin_kind'] != ticket_store.SWARM_RUN_ORIGIN:
        return plugins
    seen = {(p.marketplace, p.plugin) for p in plugins}
    origin: dict[str, typing.Any] = task['origin'] or {}
    added = pydantic.TypeAdapter(list[models.AgentPlugin]).validate_python(
        origin.get('plugins') or []
    )
    return plugins + [
        p
        for p in added
        if p.marketplace in allowed and (p.marketplace, p.plugin) not in seen
    ]


def _accountable(task: dict[str, typing.Any]) -> str | None:
    """The person that the agent API token of a ticket acts for: the
    ``accountable`` of its origin record (ADR 0029: the activator of a
    swarm version, or the starter of the run). ``None``: the token has
    the roles of the service account only."""
    origin: dict[str, typing.Any] = task['origin'] or {}
    return str(origin.get('accountable') or '') or None


def _proxy_token(
    chain: dict[str, typing.Any],
    pod: uuid.UUID | None,
    egress: list[harness_egress.Grant],
) -> str | None:
    """The proxy token of a claim, or ``None`` when Imbi has no proxy
    key, the runner sent no pod, or no grant has host names or TCP
    CIDRs.

    Raises:
        _EgressTokenTooLarge: The token is too long for the proxy.

    """
    proxy = api_settings.get_harness_egress_proxy()
    secret = proxy.secret.get_secret_value()
    hosts = [host for grant in egress for host in grant.hostnames]
    cidrs = harness_egress.proxy_cidrs(egress)
    if not secret or pod is None or not (hosts or cidrs):
        return None
    token = tokens.mint_proxy_token(
        secret,
        chain_id=chain['root_ticket_id'],
        attempt=chain['attempt'],
        pod=pod,
        hosts=hosts,
        cidrs=cidrs,
    )
    if len(token) > tokens.MAX_PROXY_TOKEN_BYTES:
        raise _EgressTokenTooLarge(len(token))
    return token


async def _root_pins(
    db: graph.Graph,
    agent_id: str,
    version: int,
    nodes: dict[str, _AgentNode],
) -> tuple[list[str], list[BundleSubagent]]:
    """The egress destinations and the subagent tree of a pinned agent
    version. The egress includes that of each enabled agent in the
    tree: the pod gets them all at the start of the chain, so each
    child task has its egress."""
    records = await db.execute(
        _VERSION_QUERY, {'id': agent_id, 'n': version}, ['snapshot']
    )
    raw: typing.Any = (
        graph.parse_agtype(records[0]['snapshot']) if records else None
    )
    snapshot: dict[str, typing.Any] = (
        json.loads(raw) if isinstance(raw, str) else raw or {}
    )
    slugs = _tree_union(
        agent_id,
        _settings(snapshot.get('settings')).egress_destinations,
        agents_api.stored_subagents(snapshot.get('subagents')),
        nodes,
        lambda s: s.egress_destinations,
    )
    return slugs, _subagents(agent_id, snapshot, nodes)


async def _root_egress(
    db: graph.Graph,
    store: harness.HarnessStore,
    task: dict[str, typing.Any],
    chain: dict[str, typing.Any],
    nodes: dict[str, _AgentNode],
) -> list[harness_egress.Grant]:
    """The egress allowlist of a chain that a runner pinned: the global
    destinations and those of the root task's pinned agent version.

    A destination whose current generation has no policy yet, or that
    is not for the organization, is left out (fail closed), with an
    ``egress.destination_pending`` event on the task. The chain keeps
    the list for the claims of its child tasks, and freezes the subagent
    tree for ``create_child_task``.
    """
    root = task
    if task['id'] != chain['root_ticket_id']:
        root = await store.task_agent(chain['root_ticket_id']) or task
    slugs, tree = await _root_pins(
        db, root['agent_id'], root['agent_version'], nodes
    )
    grants, pending = harness_egress.grants(
        await store.egress_destinations(), slugs, task['organization_id']
    )
    await store.set_chain_egress(
        chain, grants, [s.model_dump(mode='json') for s in tree]
    )
    if pending:
        await store.task_events(
            task,
            [
                (EGRESS_PENDING_EVENT, p.model_dump(mode='json'))
                for p in pending
            ],
        )
    return grants


#: The task event of a destination that a claim left out.
EGRESS_PENDING_EVENT = 'egress.destination_pending'


_MEMBERSHIPS_QUERY: typing.LiteralString = """
MATCH (:ServiceAccount {{slug: {slug}}})-[:MEMBER_OF]->(o:Organization)
RETURN o.id AS id
"""


async def _only_in_organization(
    db: graph.Graph, service_account: str, organization_id: str
) -> bool:
    """Whether the service account is a member of this organization
    only. An agent API token is minted only then: its roles in another
    organization must not apply (plan P7)."""
    records = await db.execute(
        _MEMBERSHIPS_QUERY, {'slug': service_account}, ['id']
    )
    found = {str(graph.parse_agtype(r['id'])) for r in records}
    return found <= {organization_id}


def _unprocessable(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=422, detail=detail)


def _conflict(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': error, 'message': message}
    )


def _pool_response(
    pool: dict[str, typing.Any],
    org_slugs: dict[str, str],
    runners: list[dict[str, typing.Any]],
    visible_org: str | None,
) -> PoolResponse:
    """Return a pool and its runners.

    With ``visible_org`` (a caller who is not a platform administrator),
    the allowlist shows only that organization, the service account is
    hidden, and a runner with a chain of another organization shows
    only its state: no chain, instance, or image version.
    """
    items: list[RunnerResponse] = []
    for runner in runners:
        chain: RunnerChain | None = None
        foreign = (
            visible_org is not None
            and runner['chain_id'] is not None
            and runner['chain_organization_id'] != visible_org
        )
        if foreign:
            runner = {**runner, 'instance': None, 'image_version': None}
        elif runner['chain_id'] is not None:
            chain = RunnerChain(
                root_task_id=runner['chain_id'],
                short_id=runner['chain_short_id'],
                organization_slug=org_slugs.get(
                    runner['chain_organization_id'] or ''
                ),
                attempt=runner['attempt'],
                state=runner['chain_state'],
                fence_error=runner['fence_error'],
                egress=runner['chain_egress'] or [],
            )
        items.append(RunnerResponse.model_validate({**runner, 'chain': chain}))
    org_ids = [str(org_id) for org_id in pool['organization_ids']]
    if visible_org is not None:
        org_ids = [org_id for org_id in org_ids if org_id == visible_org]
    return PoolResponse.model_validate(
        {
            **pool,
            'organizations': sorted(
                org_slugs.get(org_id, org_id) for org_id in org_ids
            ),
            'service_account': (
                pool['service_account'] if visible_org is None else None
            ),
            'runners': items,
        }
    )


async def _chain_task(
    caller: harness_auth.HarnessCaller,
    short_id: str,
    db: graph.Graph,
    store: tickets.TicketStore,
) -> dict[str, typing.Any]:
    """Return a task of the agent token's chain, of the token's agent.

    The service account must still be a member of the organization of
    the token, as on the ADR 0020 harness routes.

    Raises:
        403: Not a member of the organization, another chain, or
            another agent.
        404: No such task in the organization of the token.

    """
    grant = caller.grant
    if grant is None:  # pragma: no cover - AgentCaller has a grant
        raise RuntimeError('an agent caller has no grant')
    org_slug = (await organization_slugs(db, [grant.organization_id])).get(
        grant.organization_id
    )
    if org_slug is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        )
    await autonomous.require_organization_membership(
        db, caller.auth, org_slug=org_slug
    )
    task = await store.get(grant.organization_id, short_id.upper())
    if task is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Task {short_id!r} not found'
        )
    account = caller.auth.service_account
    if (task['chain_id'] or task['id']) != grant.chain_id:
        raise autonomous.forbidden(
            'chain_forbidden',
            f'Task {task["short_id"]} is not in the chain of the token.',
        )
    if account is None or account.id != task['service_account_id']:
        raise autonomous.forbidden(
            'agent_task_forbidden',
            f'The token is not for the agent of task {task["short_id"]}.',
        )
    return task


# --- Endpoints ---------------------------------------------------------

harness_router = fastapi.APIRouter(prefix='/harness', tags=['Agent Harness'])


async def _require_platform_admin(
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> permissions.AuthContext:
    """Return the caller when it is a platform administrator.

    Raises:
        403: The caller is not a platform administrator.

    """
    if not auth.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only platform administrators can change runner pools',
        )
    return auth


_require_write = _require_platform_admin


@harness_router.get('/pools', response_model=list[PoolResponse])
async def list_harness_pools(
    db: graph.Pool,
    store: harness.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    organization: typing.Annotated[
        str | None,
        fastapi.Query(description='The slug of the organization to see.'),
    ] = None,
) -> list[PoolResponse]:
    """List runner pools and their runners that are not offline.

    A platform administrator sees every pool and chain; with
    ``organization``, only the pools that serve it. Every other caller
    needs ``harness_pool:read`` and ``organization``, must be a member
    of it, and sees only the pools that serve it and its own chains.

    Raises:
        403: No ``harness_pool:read``, or not a member.
        422: ``organization`` is missing.

    """
    org_id: str | None = None
    if organization is not None and auth.is_admin:
        # A platform administrator needs no membership.
        records = await db.execute(
            _ORGS_BY_SLUG_QUERY, {'slugs': [organization]}, ['id', 'slug']
        )
        if not records:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Organization with slug {organization!r} not found',
            )
        org_id = str(graph.parse_agtype(records[0]['id']))
    elif organization is not None:
        org_id = await organizations.check_member(organization, db, auth)
    if not auth.is_admin:
        if 'harness_pool:read' not in auth.permissions:
            raise fastapi.HTTPException(
                status_code=403,
                detail='Permission denied: harness_pool:read required',
            )
        if org_id is None:
            raise _unprocessable('organization is required')
    pools = [
        pool
        for pool in await store.pools()
        if org_id is None
        or not pool['organization_ids']
        or org_id in pool['organization_ids']
    ]
    runners = await store.runners([pool['name'] for pool in pools])
    ids = {org for pool in pools for org in pool['organization_ids']}
    ids |= {r['chain_organization_id'] for r in runners} - {None}
    org_slugs = await organization_slugs(db, sorted(ids))
    return [
        _pool_response(
            pool,
            org_slugs,
            [r for r in runners if r['pool'] == pool['name']],
            None if auth.is_admin else org_id,
        )
        for pool in pools
    ]


def _queue_rate_key(request: fastapi.Request) -> str:
    return (
        f'{rate_limit.get_rate_limit_key(request)}'
        f':pool-queue:{request.path_params.get("name", "")}'
    )


class PoolQueue(pydantic.BaseModel):
    pool: str
    #: The tasks that a new runner of the pool could claim now.
    queued: int


def _basic_credentials(request: fastapi.Request) -> tuple[str, str]:
    """The user and password of an HTTP Basic ``Authorization`` header.

    Raises:
        401: No Basic credentials.

    """
    scheme, _, value = request.headers.get('authorization', '').partition(' ')
    user = password = sep = ''
    try:
        user, sep, password = (
            base64.b64decode(value, validate=True).decode().partition(':')
        )
    except (binascii.Error, UnicodeDecodeError):
        pass
    if scheme.lower() != 'basic' or not sep:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Pool credential required (HTTP Basic)',
            headers={'WWW-Authenticate': 'Basic'},
        )
    return user, password


@harness_router.get('/pools/{name}/queue', response_model=PoolQueue)
# Each call checks a password hash. Per pool and source, so the pools
# that one KEDA operator polls (30 s by default) do not share a bucket;
# and per source overall, so new pool names in the URL do not buy more
# guesses (about 300 pools at the default interval).
@rate_limit.limiter.limit('600/minute')  # type: ignore[untyped-decorator]
@rate_limit.limiter.limit(  # type: ignore[untyped-decorator]
    '30/minute', key_func=_queue_rate_key
)
async def harness_pool_queue(
    name: str,
    request: fastapi.Request,
    db: graph.Pool,
    store: harness.Store,
) -> PoolQueue:
    """The work waiting for a new runner of the pool, for an autoscaler.

    KEDA's ``metrics-api`` scaler polls this. It has no OAuth client
    credentials flow, so the caller sends the pool credential (its
    ``client_id`` and ``client_secret``) as HTTP Basic credentials.
    The count follows the claim rules: the pool's labels and
    organizations, and each agent's free places. ``imbi_harness_pool_queued``
    on ``/metrics`` has the same number.

    Raises:
        401: No pool credential, or a wrong one.
        403: No such pool, or the credential is not the pool's: one
            answer for both, so the route does not list pool names.

    """
    client_id, client_secret = _basic_credentials(request)
    _, service_account = await auth_endpoints.verify_client_credential(
        db, client_id, client_secret
    )
    pool = await store.pool(name)
    # The id, not the slug: a slug can be reused after a deletion.
    if pool is None or pool['service_account_id'] != service_account.id:
        raise fastapi.HTTPException(
            status_code=403, detail='Not the credential of this pool'
        )
    agents, limits = await eligible_agents(db)
    return PoolQueue(
        pool=name, queued=await store.queue_depth(pool, agents, limits)
    )


@harness_router.post('/pools', status_code=201, response_model=PoolResponse)
async def create_harness_pool(
    data: PoolCreate,
    db: graph.Pool,
    store: harness.Store,
    _auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(_require_write)
    ],
) -> PoolResponse:
    """Create a runner pool.

    Raises:
        403: Not a platform administrator.
        409: A pool has this name.
        422: An unknown organization or service account.

    """
    org_ids = await _org_ids(db, data.organizations)
    account_id = await _service_account_id(db, data.service_account)
    try:
        pool = await store.create_pool(
            data.name,
            description=data.description,
            labels=sorted(set(data.labels)),
            organization_ids=org_ids,
            service_account=data.service_account,
            service_account_id=account_id,
            exclusive=data.exclusive,
        )
    except harness.PoolExists as err:
        raise _conflict('pool_exists', f'Pool {data.name!r} exists') from err
    return _pool_response(
        pool, await organization_slugs(db, org_ids), [], None
    )


@harness_router.patch('/pools/{name}', response_model=PoolResponse)
async def update_harness_pool(
    name: str,
    data: PoolUpdate,
    db: graph.Pool,
    store: harness.Store,
    _auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(_require_write)
    ],
) -> PoolResponse:
    """Change a runner pool. The next claim of each runner of the pool
    uses the new labels and allowlist.

    Raises:
        403: Not a platform administrator.
        404: No such pool.
        422: An unknown organization or service account.

    """
    changes: dict[str, typing.Any] = {}
    fields = data.model_fields_set
    if 'description' in fields:
        changes['description'] = data.description
    if data.labels is not None:
        changes['labels'] = sorted(set(data.labels))
    if data.exclusive is not None:
        changes['exclusive'] = data.exclusive
    if data.organizations is not None:
        changes['organization_ids'] = await _org_ids(db, data.organizations)
    if data.service_account is not None:
        changes['service_account_id'] = await _service_account_id(
            db, data.service_account
        )
        changes['service_account'] = data.service_account
    pool = await store.update_pool(name, changes)
    if pool is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Pool {name!r} not found'
        )
    runners = await store.runners([name])
    return _pool_response(
        pool,
        await organization_slugs(db, pool['organization_ids']),
        runners,
        None,
    )


@harness_router.delete('/pools/{name}', status_code=204)
async def delete_harness_pool(
    name: str,
    store: harness.Store,
    _auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(_require_write)
    ],
) -> None:
    """Delete a runner pool with no live runner.

    Raises:
        403: Not a platform administrator.
        404: No such pool.
        409: ``pool_in_use``: a runner of the pool is not offline.

    """
    try:
        deleted = await store.delete_pool(name)
    except harness.PoolInUse as err:
        raise _conflict(
            'pool_in_use', f'Pool {name!r} has runners that are not offline'
        ) from err
    if not deleted:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Pool {name!r} not found'
        )


@harness_router.post(
    '/runners', status_code=201, response_model=RunnerRegistered
)
async def register_harness_runner(
    data: RunnerRegister,
    store: harness.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> RunnerRegistered:
    """Register a runner with the pool credential.

    The caller is the service account of the pool. The runner gets the
    labels and the organization allowlist of the pool. Keep the
    returned credentials: they are not shown again.

    Raises:
        403: ``pool_forbidden``: the caller is not the service account
            of the pool, or there is no such pool.

    """
    pool = await store.pool(data.pool)
    account = auth.service_account
    if (
        pool is None
        or account is None
        # The id, not the slug: a new service account can take the
        # slug of a deleted one.
        or account.id != pool['service_account_id']
    ):
        raise autonomous.forbidden(
            'pool_forbidden',
            f'Principal {auth.principal_name!r} cannot register runners of '
            f'pool {data.pool!r}.',
        )
    runner, runner_token, executor_token = await store.register(
        pool, instance=data.instance, image_version=data.image_version
    )
    return RunnerRegistered(
        runner_id=runner['id'],
        runner_token=runner_token,
        executor_token=executor_token,
        labels=pool['labels'],
        lease_seconds=harness_store.LEASE_SECONDS,
        lease_expires_at=runner['lease_expires_at'],
    )


@harness_router.post(
    '/runners/{runner_id}/heartbeat', response_model=RunnerLease
)
async def heartbeat_harness_runner(
    runner: harness_auth.Runner,
    store: harness.Store,
    db: graph.Pool,
    tasks: tickets.Store,
    data: RunnerHeartbeat | None = None,
) -> RunnerLease:
    """Renew the lease of the runner, and the agent API tokens of the
    open tasks of its chain that ``tasks`` names.

    Raises:
        401: ``invalid_runner_credential``: the runner is lost. It
            stops every SDK instance and exits.

    """
    row = await store.heartbeat(runner['id'])
    if row is None:  # pragma: no cover - lost between the two reads
        raise fastapi.HTTPException(
            status_code=401,
            detail={
                'error': 'invalid_runner_credential',
                'message': 'The runner is not live',
            },
        )
    api_tokens: dict[str, ApiToken] = {}
    if data is not None and data.tasks and row['chain_id'] is not None:
        try:
            api_tokens = await _renew_api_tokens(
                db, store, tasks, row, data.tasks
            )
        except Exception:
            # The lease is renewed already. A renewal error must not fail
            # the heartbeat, or the runner is fenced. It keeps its tokens
            # until the next heartbeat.
            LOGGER.exception(
                'Agent API token renewal failed for runner %s', runner['id']
            )
    return RunnerLease(
        state=row['state'],
        chain_id=row['chain_id'],
        lease_seconds=harness_store.LEASE_SECONDS,
        lease_expires_at=row['lease_expires_at'],
        api_tokens=api_tokens,
    )


async def _renew_api_tokens(
    db: graph.Graph,
    store: harness.HarnessStore,
    tasks: tickets.TicketStore,
    runner: dict[str, typing.Any],
    short_ids: list[str],
) -> dict[str, ApiToken]:
    """New agent API tokens for the open tasks of the runner's chain.

    A task of another chain, a closed task, or a chain that is not the
    runner's current attempt gets none.
    """
    chain = await store.chain(runner['chain_id'])
    if (
        chain is None
        or chain['state'] != 'running'
        or chain['runner_id'] != runner['id']
    ):
        return {}
    grant = tokens.AgentGrant(
        chain_id=chain['root_ticket_id'],
        attempt=chain['attempt'],
        runner_id=runner['id'],
        organization_id=chain['organization_id'],
    )
    org_slugs = await organization_slugs(db, [chain['organization_id']])
    renewed: dict[str, ApiToken] = {}
    for short_id in short_ids:
        task = await tasks.get(chain['organization_id'], short_id.upper())
        if (
            task is None
            or (task['chain_id'] or task['id']) != chain['root_ticket_id']
            or task['status'] == 'closed'
        ):
            continue
        accounts = await db.match(
            models.ServiceAccount, {'id': task['service_account_id']}
        )
        if (
            not accounts
            or not accounts[0].is_active
            or not await _only_in_organization(
                db, accounts[0].slug, chain['organization_id']
            )
        ):
            continue
        token, expires = tokens.mint_agent_api_token(
            accounts[0].slug,
            grant,
            organization_slug=org_slugs.get(chain['organization_id'], ''),
            agent_id=task['agent_id'],
            task_id=str(task['id']),
            lease_seconds=harness_store.LEASE_SECONDS,
            accountable=_accountable(task),
        )
        renewed[task['short_id']] = ApiToken(token=token, expires_at=expires)
    return renewed


#: The uid of the runner pod, sent by the runner on a claim.
_PodQuery = typing.Annotated[
    uuid.UUID | None,
    fastapi.Query(
        description=(
            'The uid of the runner pod. With it, a claim whose egress '
            'has host names or TCP CIDRs gets a proxy token for that pod.'
        )
    ),
]


@harness_router.post(
    '/runners/{runner_id}/claim',
    response_model=Claim,
    responses={204: {'description': 'No task waits for this runner.'}},
)
async def claim_harness_task(
    runner: harness_auth.Runner,
    db: graph.Pool,
    store: harness.Store,
    secrets: secret_broker.Store,
    tasks: tickets.Store,
    wait: typing.Annotated[
        int,
        fastapi.Query(
            ge=0,
            le=MAX_CLAIM_WAIT_SECONDS,
            description='Seconds to wait for a task (long poll).',
        ),
    ] = 0,
    pod: _PodQuery = None,
) -> Claim | fastapi.Response:
    """Claim the oldest task that the runner may run; pin its chain.

    The task is ``queued``, its agent is enabled and under
    ``max_concurrent_tasks``, the runner has every label that the
    agent requires, and the pool serves its organization. Return the
    task, the identity bundle, and an agent token for the chain, or
    ``204`` when no task comes in ``wait`` seconds. With ``pod``, the
    claim has a proxy token when a grant has host names or TCP CIDRs.

    Raises:
        401: ``invalid_runner_credential``.
        409: ``runner_busy``: the runner holds a chain.

    """
    if runner['state'] != 'idle':
        raise _conflict('runner_busy', 'The runner holds a chain')
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        # Read the agents again on each attempt, so an agent disabled or
        # changed during the long poll is not dispatched. They are in the
        # graph, not in the claim transaction; the gap is one query.
        agents, limits = await eligible_agents(db)
        try:
            claimed = await store.claim(runner, agents, limits)
        except harness.RunnerBusy as err:
            raise _conflict('runner_busy', 'The runner holds a chain') from err
        if claimed is not None:
            delivered = await _deliver(
                db,
                store,
                secrets,
                tasks,
                runner,
                claimed,
                pinned=True,
                pod=pod,
            )
            if delivered is not None:
                return delivered
            continue
        remaining = deadline - loop.time()
        if remaining <= 0:
            return fastapi.Response(status_code=204)
        await asyncio.sleep(min(CLAIM_POLL_SECONDS, remaining))


@harness_router.post(
    '/runners/{runner_id}/chain/claim',
    response_model=Claim,
    responses={204: {'description': 'No child task waits.'}},
)
async def claim_harness_child_task(
    runner: harness_auth.Runner,
    db: graph.Pool,
    store: harness.Store,
    secrets: secret_broker.Store,
    tasks: tickets.Store,
    pod: _PodQuery = None,
) -> Claim | fastapi.Response:
    """Claim the oldest queued child task of the runner's chain.

    Only the runner that holds a chain can claim its child tasks. The
    claim has the egress of the chain, and a proxy token as for
    ``claim``.

    Raises:
        401: ``invalid_runner_credential``.

    """
    while (claimed := await store.claim_child(runner)) is not None:
        delivered = await _deliver(
            db, store, secrets, tasks, runner, claimed, pinned=False, pod=pod
        )
        if delivered is not None:
            return delivered
    return fastapi.Response(status_code=204)


@harness_router.post(
    '/runners/{runner_id}/finish', response_model=RunnerFinished
)
async def finish_harness_runner(
    runner: harness_auth.Runner, store: harness.Store
) -> RunnerFinished:
    """End the runner. Its credentials and agent tokens stop working.

    When every task of its chain is closed, the chain is ``done``.
    Otherwise the chain is fenced as for a lost runner, and goes back
    to the queue after the fencers succeed and the grace period passes.

    Raises:
        401: ``invalid_runner_credential``.

    """
    chain = await store.finish(runner['id'])
    return RunnerFinished(chain_state=chain['state'] if chain else None)


@harness_router.get(
    '/tickets/{short_id}/events',
    response_model=list[tasks_api.AgentTaskEventResponse],
    name='list_harness_ticket_events',
)
async def list_harness_task_events(
    short_id: str,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    after_seq: typing.Annotated[int, fastapi.Query(ge=0)] = 0,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=1000)] = 100,
) -> list[dict[str, typing.Any]]:
    """List the events of a task of the chain after ``after_seq``.

    The harness reads human input here at each turn boundary.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such task.

    """
    task = await _chain_task(caller, short_id, db, store)
    return await store.read_log(task, after_seq, limit)


def _linked_entry(
    kind: typing.Literal['child', 'prerequisite'], row: dict[str, typing.Any]
) -> HistoryEntry:
    """The status and the outcome of a child or prerequisite ticket.

    An agent writes the title of a ticket that an agent starts, and it
    can quote webhook text from any ticket of its chain. Thus the entry
    of a webhook ticket or of an agent ticket is untrusted (``webhook``).
    """
    text = f'{row["short_id"]} {row["title"]}: {row["status"]}'
    if row['outcome']:
        text += f', {row["outcome"]}'
    if row['outcome_reason']:
        text += f' ({row["outcome_reason"]})'
    return HistoryEntry(
        kind=kind,
        at=row['closed_at'] or row['created_at'],
        text=text,
        webhook=row['origin_kind']
        in ('webhook', *ticket_store.CHILD_ORIGIN_KINDS),
    )


def _side(side: dict[str, typing.Any]) -> str:
    """One side of a handoff: the person, or the agent."""
    if side.get('kind') == 'person':
        return str(side.get('assignee'))
    return f'agent {side.get("agent_id")}'


def _event_entry(event: dict[str, typing.Any], webhook: bool) -> HistoryEntry:
    """A human comment, the result of an earlier session (its last agent
    message), a handoff with its note, or a reopen with the outcome
    before it, its reason, and the note of a new assignee.

    An agent can quote the text of a webhook ticket in the note of its
    handoff, so that note of a webhook ticket is untrusted. A result can
    also quote content that a tool fetched (a web page, a log, a PR
    comment), so a result is always untrusted. A turn or a hand-off
    written by an agent or by a workflow (the ``system`` account) can
    copy text from an outside source, so it is untrusted as well; only
    a human's text is trusted.
    """
    payload: dict[str, typing.Any] = event['payload']
    untrusted = event['actor_kind'] != 'human'
    if event['type'] == 'turn':
        agent = event['actor_kind'] == 'agent'
        return HistoryEntry(
            kind='result' if agent else 'comment',
            at=event['at'],
            actor=event['actor_id'],
            text=payload.get('body') or '',
            webhook=untrusted,
        )
    reopen = event['type'] == 'reopened'
    sides: dict[str, typing.Any] = (
        payload.get('assignee') or {} if reopen else payload
    )
    lines = [f'was {payload["outcome"]}'] if reopen else []
    if sides:
        lines.append(
            f'from {_side(sides.get("from") or {})}'
            f' to {_side(sides.get("to") or {})}'
        )
    # A reopen that gives the ticket to a new assignee keeps the note
    # of that hand-off too.
    if reopen and (reason := payload.get('reason')):
        lines.append(f'Reason: {reason}')
    if note := payload.get('note'):
        lines.append(f'Note: {note}')
    return HistoryEntry(
        kind='reopen' if reopen else 'handoff',
        at=event['at'],
        actor=event['actor_id'],
        text='\n'.join(lines),
        webhook=webhook or untrusted,
    )


def _request_entry(row: dict[str, typing.Any], webhook: bool) -> HistoryEntry:
    """A resolved request: what the agent asked and what it got.

    The agent can quote the text of a webhook ticket in its question, so
    the request of a webhook ticket is untrusted (``webhook``).
    """
    resolution: dict[str, typing.Any] = row['resolution'] or {}
    lines = [f'{row["kind"]} request "{row["title"]}": {row["status"]}']
    if resolution.get('answer'):
        lines.append(f'Answer: {resolution["answer"]}')
    if resolution.get('constraints'):
        lines.append(f'Constraints: {"; ".join(resolution["constraints"])}')
    return HistoryEntry(
        kind='request',
        at=row['resolved_at'],
        actor=row['resolved_by'],
        text='\n'.join(lines),
        webhook=webhook,
    )


def cut_history(entries: list[HistoryEntry], max_bytes: int) -> TicketHistory:
    """Keep the newest entries whose text fits in ``max_bytes``."""
    size = 0
    kept = 0
    for entry in reversed(entries):
        size += len(entry.text.encode())
        if size > max_bytes:
            break
        kept += 1
    return TicketHistory(
        entries=entries[len(entries) - kept :], cut=len(entries) - kept
    )


@harness_router.get(
    '/tickets/{short_id}/history', response_model=TicketHistory
)
async def read_harness_ticket_history(
    short_id: str,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    max_seq: typing.Annotated[int | None, fastapi.Query(ge=0)] = None,
) -> TicketHistory:
    """Return the history of a ticket of the chain, for a new session.

    A new session reads events only after ``last_seq``, so it reads
    what happened before here. It sends ``last_seq`` as ``max_seq``, so
    a comment written after the session opened is not here as well as
    in the events. The history has comments (human turns), the result
    (last agent message) of each earlier session, handoffs, resolved
    and withdrawn requests, and the status and outcome of
    prerequisite tickets and of the tickets that it delegated (also
    after a move to another parent), oldest first. When the text is
    larger than :data:`MAX_HISTORY_BYTES`, the oldest entries are left
    out and ``cut`` is their number. ``webhook`` marks untrusted text.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such ticket.

    """
    task = await _chain_task(caller, short_id, db, store)
    (events, requests), relations, delegated = await asyncio.gather(
        store.history(task, max_seq),
        store.relations(task),
        store.delegated(task),
    )
    webhook = task['origin_kind'] == 'webhook'
    entries = [
        *(_event_entry(event, webhook) for event in events),
        *(_request_entry(row, webhook) for row in requests),
        *(_linked_entry('child', row) for row in delegated),
        *(_linked_entry('prerequisite', row) for row in relations['requires']),
    ]
    entries.sort(key=lambda entry: entry.at)
    return cut_history(entries, MAX_HISTORY_BYTES)


@harness_router.post(
    '/tickets/{short_id}/links',
    response_model=tasks_api.TicketLink,
    status_code=201,
    responses=tasks_api.LINK_EXISTS_RESPONSE,
    name='add_harness_ticket_link',
)
async def add_harness_ticket_link(
    short_id: str,
    data: tasks_api.TicketLinkSet,
    response: fastapi.Response,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
) -> dict[str, typing.Any]:
    """Add a link, for example a pull request, to a task of the chain.

    The task gets a ``link.added`` event, with the agent as the actor.
    When the task has the URL, nothing changes and the status is 200.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such task.
        409: ``task_closed`` or ``task_archived``.

    """
    task = await _chain_task(caller, short_id, db, store)
    if task['status'] == 'closed':
        raise _conflict('task_closed', f'Task {task["short_id"]} is closed')
    with tasks_api.relation_errors():
        row, created = await store.add_link(
            task['organization_id'],
            task['short_id'],
            tickets.Link(data.url, data.title, data.kind),
            tickets.Actor('agent', task['agent_id'], 'harness'),
        )
    if not created:
        response.status_code = 200
    return row


@harness_router.put(
    '/tickets/{short_id}/projects/{project}',
    response_model=AttachedProject,
    name='attach_harness_ticket_project',
)
async def attach_harness_task_project(
    short_id: str,
    project: str,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    secrets: secret_broker.Store,
) -> AttachedProject:
    """Associate a project of the org with a task of the chain.

    ``project`` is a project id or slug. The task gets a
    ``project.associated`` event, with the agent as the actor. A secret
    resolution reads the task's projects when it is made, so the next
    one covers the project. When the project is associated, nothing
    changes. ``secrets`` is what the agent may request after it.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such task.
        409: ``task_closed`` or ``task_archived``.
        422: The project is not in the org, or the slug is not unique.

    """
    task = await _chain_task(caller, short_id, db, store)
    if task['status'] == 'closed':
        raise _conflict('task_closed', f'Task {task["short_id"]} is closed')
    org_id = task['organization_id']
    org_slug = (await organization_slugs(db, [org_id])).get(org_id, '')
    [(project_id, slug)] = await tasks_api.project_slugs(
        db, org_slug, [project]
    )
    with tasks_api.relation_errors():
        await store.associate_project(
            org_id,
            task['short_id'],
            project_id,
            slug,
            tickets.Actor('agent', task['agent_id'], 'harness'),
        )
    project_ids = [p['project_id'] for p in task['projects']]
    return AttachedProject(
        project_id=project_id,
        project_slug=slug,
        secrets=await _secret_references(
            secrets, task, list(dict.fromkeys([*project_ids, project_id]))
        ),
    )


@harness_router.delete(
    '/tickets/{short_id}/projects/{project}',
    response_model=AttachedProject,
    name='detach_harness_ticket_project',
)
async def detach_harness_task_project(
    short_id: str,
    project: str,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    secrets: secret_broker.Store,
) -> AttachedProject:
    """Remove a project of the org from a task of the chain.

    ``project`` is a project id or slug. The task gets a
    ``project.dissociated`` event, with the agent as the actor. A secret
    resolution reads the task's projects when it is made, so the next
    one no longer covers the project. When the project is not
    associated, nothing changes. ``secrets`` is what the agent may
    request after it.

    The task keeps at least one project: a grant that lists projects
    never matches a task with none, so its next ``model_inference`` key
    renewal would fail. Attach the next project first.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such task.
        409: ``task_closed``, ``task_archived``, or ``last_project``
            (it is the task's only project).
        422: The project is not in the org, or the slug is not unique.

    """
    task = await _chain_task(caller, short_id, db, store)
    if task['status'] == 'closed':
        raise _conflict('task_closed', f'Task {task["short_id"]} is closed')
    org_id = task['organization_id']
    org_slug = (await organization_slugs(db, [org_id])).get(org_id, '')
    [(project_id, slug)] = await tasks_api.project_slugs(
        db, org_slug, [project]
    )
    if [p['project_id'] for p in task['projects']] == [project_id]:
        raise _conflict(
            'last_project',
            f'Project {slug} is the only project of task '
            f'{task["short_id"]}; attach the next project first',
        )
    with tasks_api.relation_errors():
        await store.dissociate_project(
            org_id,
            task['short_id'],
            project_id,
            tickets.Actor('agent', task['agent_id'], 'harness'),
        )
    return AttachedProject(
        project_id=project_id,
        project_slug=slug,
        secrets=await _secret_references(
            secrets,
            task,
            [
                p['project_id']
                for p in task['projects']
                if p['project_id'] != project_id
            ],
        ),
    )


async def _check_chain_fits(
    runners: harness.HarnessStore,
    chain_id: uuid.UUID,
    settings: models.AgentSettings,
    agent_slug: str,
) -> None:
    """Raise 409 when the runner of the chain does not have a label
    that the child agent needs (``runner_label_missing``), or its pod
    does not have an egress destination of the child agent
    (``egress_destination_missing``)."""
    labels = await runners.runner_labels(chain_id) or []
    missing = sorted(set(settings.required_labels) - set(labels))
    if missing:
        raise _conflict(
            'runner_label_missing',
            f'The runner of the chain does not have the labels '
            f'{", ".join(missing)} that agent {agent_slug!r} needs',
        )
    held = {g['slug'] for g in await runners.chain_egress(chain_id) or []}
    missing = sorted(set(settings.egress_destinations) - held)
    if missing:
        raise _conflict(
            'egress_destination_missing',
            f'The pod of the chain does not have the egress destinations '
            f'{", ".join(missing)} that agent {agent_slug!r} needs',
        )


async def _chain_tree(
    db: graph.Graph,
    runners: harness.HarnessStore,
    parent: dict[str, typing.Any],
    chain_id: uuid.UUID,
) -> list[BundleSubagent]:
    """The subagent tree that the root claim of a running chain froze.

    A running chain that started before the freeze existed reads it
    now. The token check also refuses a chain that does not run, but
    the chain can stop after that check.

    Raises:
        409: ``chain_not_running``.

    """
    chain = await runners.chain(chain_id)
    if chain is None or chain['state'] != 'running':
        raise _conflict(
            'chain_not_running',
            f'The chain of task {parent["short_id"]} does not run',
        )
    frozen: list[dict[str, typing.Any]] | None = chain['subagents']
    if frozen is not None:
        return [BundleSubagent.model_validate(s) for s in frozen]
    return _subagents(
        parent['agent_id'],
        (await _bundle(db, parent)).snapshot,
        await _agent_nodes(db),
    )


@harness_router.post(
    '/tickets/{short_id}/children',
    status_code=201,
    response_model=tasks_api.AgentTaskResponse,
    responses={
        200: {
            'model': tasks_api.AgentTaskResponse,
            'description': 'A child with this idempotency key exists.',
        },
    },
    name='create_harness_child_ticket',
)
async def create_harness_child_task(
    short_id: str,
    data: ChildTaskCreate,
    response: fastapi.Response,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    runners: harness.Store,
) -> dict[str, typing.Any]:
    """Make a child ticket (origin ``ticket``) in the chain of a ticket.

    The child agent must be in the subagent tree of the parent's pinned
    agent version: a subagent, or a subagent of a subagent, and so on.
    The root claim froze the tree, so a later change to an agent does
    not change it for the running chain. A chain that started before
    Imbi froze the tree reads it at each call, so for it a later change
    to an agent in the tree does change it.
    ``agent_id``, when set, names it instead of ``agent_slug``.
    With ``output_fields``, the child must return structured output, as
    the agent of a workflow agent step does.

    The child has the owner and the project of its parent. Only the
    runner of the chain can claim it, so its agent must not need a
    label that the runner does not have.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent, ``delegation_depth`` (the
            parent is itself a child ticket: delegation depth is capped
            at 2), ``subagent_forbidden`` (the child agent is not in the
            subagent tree of the parent's pinned agent version), or
            ``owner_forbidden`` (the owner of the parent can no longer
            make agent tasks in the organization).
        404: No such task.
        409: The parent is closed, its chain does not run
            (``chain_not_running``), the child agent is disabled, or the
            runner of the chain does not have a label that the child
            agent needs (``runner_label_missing``), or the pod of the
            chain does not have an egress destination that the child
            agent has (``egress_destination_missing``).
        422: No such agent, a budget over its task budget, or a
            required custom field with no value or default, or a custom
            field that is not valid (``custom_fields_invalid``). A repeat
            with the idempotency key returns the child before this check.

    """
    parent = await _chain_task(caller, short_id, db, store)
    if parent['status'] == 'closed':
        raise _conflict('task_closed', f'Task {parent["short_id"]} is closed')
    if parent['origin_kind'] in ticket_store.CHILD_ORIGIN_KINDS:
        raise autonomous.forbidden(
            'delegation_depth',
            f'Task {parent["short_id"]} is a child ticket; delegation '
            'depth is capped at 2.',
        )
    org_slugs = await organization_slugs(db, [parent['organization_id']])
    if not await tasks_api.may_create(
        db, org_slugs.get(parent['organization_id'], ''), parent['owner']
    ):
        raise autonomous.forbidden(
            'owner_forbidden',
            f'{parent["owner"]!r} can no longer make agent tasks in the '
            'organization.',
        )
    origin_id = str(parent['id'])
    if data.idempotency_key is not None:
        existing = await store.find_by_idempotency_key(
            parent['organization_id'], 'task', origin_id, data.idempotency_key
        )
        if existing is not None:
            response.status_code = 200
            return existing
    if data.agent_id is not None:
        query, params = _AGENT_BY_ID_QUERY, {'id': data.agent_id}
    else:
        query, params = _AGENT_QUERY, {'slug': data.agent_slug}
    records = await db.execute(
        query, params | {'org_id': parent['organization_id']}, ['a']
    )
    agent: typing.Any = (
        graph.parse_agtype(records[0]['a']) if records else None
    )
    chain_id = parent['chain_id'] or parent['id']
    tree = await _chain_tree(db, runners, parent, chain_id)
    if not isinstance(agent, dict):
        raise _unprocessable(
            f'Agent {data.agent_slug!r} not found; the subagents of this '
            f'agent are: {_subagent_slugs(tree)}'
        )
    agent = typing.cast('dict[str, typing.Any]', agent)
    if str(agent['id']) not in {s.agent_id for s in tree}:
        raise autonomous.forbidden(
            'subagent_forbidden',
            f'Agent {data.agent_slug!r} is not a subagent of the pinned '
            f'version of the agent of task {parent["short_id"]}; its '
            f'subagents are: {_subagent_slugs(tree)}',
        )
    if not agent.get('enabled', True):
        raise _conflict(
            'agent_disabled', f'Agent {data.agent_slug!r} is disabled'
        )
    settings = _settings(agent.get('settings'))
    await _check_chain_fits(runners, chain_id, settings, data.agent_slug)
    budget = tasks_api.task_budget(settings, data.budget)
    agent_id = str(agent['id'])
    service_account_id = await agents_api.ensure_service_account(
        db, agent_id, str(agent.get('name', data.agent_slug))
    )
    agent_version = int(agent.get('version') or 1)
    prompt_version = agent.get('prompt_version')
    origin = {
        'kind': 'ticket',
        'task_id': origin_id,
        'short_id': parent['short_id'],
        'agent_id': parent['agent_id'],
    }
    # The agent API token of the child acts for the same person as the
    # token of its parent (ADR 0029), so a child has no more access.
    accountable = _accountable(parent)
    if accountable is not None:
        origin['accountable'] = accountable
    new_task = tickets.NewTask(
        organization_id=parent['organization_id'],
        agent_id=agent_id,
        agent_version=agent_version,
        prompt_version=prompt_version,
        service_account_id=service_account_id,
        title=data.title,
        description=data.description,
        origin_kind='ticket',
        origin_id=origin_id,
        origin=origin,
        idempotency_key=data.idempotency_key,
        owner=parent['owner'],
        budget=budget,
        chain_id=chain_id,
        output_schema=agent_step.output_schema(data.output_fields),
    )
    # The child gets the values of the parent that its blueprints
    # declare, then the values that it sends, then the defaults.
    inherited = await custom_fields.declared_values(
        db,
        new_task.type,
        new_task.priority,
        new_task.labels,
        parent['custom_fields'] or {},
    )
    new_task = dataclasses.replace(
        new_task,
        custom_fields=await custom_fields.for_new(
            db,
            new_task.type,
            new_task.priority,
            new_task.labels,
            {**inherited, **data.custom_fields},
        ),
    )
    try:
        task, created = await store.create(
            new_task,
            tickets.Actor('agent', parent['agent_id'], 'harness'),
            {
                'title': data.title,
                'description': data.description,
                'origin': origin,
                'budget': None if budget is None else str(budget),
                'agent_version': agent_version,
                'prompt_version': prompt_version,
            },
        )
    except tickets.TaskClosed as e:
        raise _conflict(
            'task_closed', f'Task {parent["short_id"]} is closed'
        ) from e
    except tickets.ChainNotRunning as e:
        raise _conflict(
            'chain_not_running',
            f'The chain of task {parent["short_id"]} does not run',
        ) from e
    if not created:
        response.status_code = 200
    return task


@harness_router.post(
    '/tickets/{short_id}/tool-calls/check',
    response_model=ToolCallVerdict,
    name='check_harness_tool_call',
)
async def check_harness_tool_call(
    short_id: str,
    data: ToolCallCheck,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    runners: harness.Store,
) -> ToolCallVerdict:
    """Count a call of a tool against its rate limit, across runners.

    The limit is ``rate_limit`` of the tool in the pinned agent
    version. A tool with no limit is allowed and not counted. A tool
    that is not configured is not allowed. A refused call is not
    counted.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent.
        404: No such task.

    """
    task = await _chain_task(caller, short_id, db, store)
    tools: dict[str, typing.Any] = (await _bundle(db, task)).snapshot.get(
        'tools'
    ) or {}
    if data.tool_key not in tools:
        return ToolCallVerdict(allowed=False, reason='tool_not_configured')
    config = models.AgentToolConfig.model_validate(tools[data.tool_key])
    if config.rate_limit is None:
        return ToolCallVerdict(allowed=True)
    limit = config.rate_limit
    allowed, count, window_start = await runners.count_tool_call(
        task['agent_id'], data.tool_key, limit.per, limit.count
    )
    return ToolCallVerdict(
        allowed=allowed,
        reason=None if allowed else 'rate_limited',
        count=count,
        limit=limit.count,
        per=limit.per,
        window_start=window_start,
    )


def _secret_error(err: providers.BrokerError) -> fastapi.HTTPException:
    """The broker error envelope, with the no-store headers."""
    error = secrets_api.broker_error(err)
    error.headers = dict(broker.NO_STORE_HEADERS)
    return error


@harness_router.post(
    '/secret-resolutions',
    status_code=201,
    response_model=SecretResolutionCreated,
)
async def create_harness_secret_resolution(
    data: SecretResolutionCreate,
    response: fastapi.Response,
    caller: harness_auth.AgentCaller,
    db: graph.Pool,
    store: tickets.Store,
    service: secret_broker.Broker,
    idempotency_key: typing.Annotated[
        str | None,
        fastapi.Header(alias='Idempotency-Key', min_length=1, max_length=200),
    ] = None,
) -> SecretResolutionCreated:
    """Ask for a secret resolution for a task of the chain.

    Imbi takes the organization, agent, project, task, and runner from
    the agent token, the chain, and the task. Exactly one grant must
    allow the request, except for ``secret://imbi/model``: that request
    needs no grant, and the model that the claim pinned for the task
    decides it. A repeat with the same ``Idempotency-Key`` gives
    the unused resolution a new handle.

    Raises:
        401: Not a current agent token.
        403: Another chain or another agent, or the request is denied.
        404: No such task.

    """
    task = await _chain_task(caller, data.short_id, db, store)
    grant = typing.cast(tokens.AgentGrant, caller.grant)
    try:
        created = await service.create_resolution(
            broker.ResolutionContext(
                organization_id=task['organization_id'],
                agent_id=task['agent_id'],
                project_ids=tuple(p['project_id'] for p in task['projects']),
                task_id=task['id'],
                runner_id=str(grant.runner_id),
                swarm_task_kind=(
                    str(task['origin'].get('task_kind'))
                    if task['origin_kind'] == ticket_store.SWARM_RUN_ORIGIN
                    else None
                ),
            ),
            broker.ResolutionRequest(
                reference=data.reference,
                purpose=data.purpose,
                ttl_seconds=data.ttl_seconds,
                delivery_mode=data.delivery.mode,
                delivery_target=data.delivery.target,
                idempotency_key=idempotency_key,
                repository=data.repository,
            ),
        )
    except providers.BrokerError as err:
        raise _secret_error(err) from None
    response.headers.update(broker.NO_STORE_HEADERS)
    return SecretResolutionCreated(
        resolution_id=created.resolution_id,
        handle=created.handle,
        state=created.state,
        expires_at=created.expires_at,
        delivery=SecretDelivery(
            mode=typing.cast(secrets_api.DeliveryMode, created.delivery_mode),
            target=created.delivery_target,
        ),
    )


@harness_router.post(
    '/executor/secret-materializations', response_model=SecretMaterialization
)
async def create_harness_secret_materialization(
    data: SecretMaterializationCreate,
    runner: harness_auth.Executor,
    service: secret_broker.Broker,
) -> fastapi.Response:
    """Return the material of a resolution, once, to its runner's
    executor.

    The response is ``no-store``. Sentry keeps no request body and no
    local variables of this route (:mod:`imbi.common.sentry`).

    Raises:
        401: ``invalid_executor_credential``.
        403: The context does not match, or a resource is disabled.
        404: No such handle.
        409: The handle or the nonce was used.
        410: The resolution expired.
        502: The provider failed.

    """
    try:
        materialization = await service.materialize(
            broker.ExecutorContext(str(runner['id'])),
            broker.MaterializeRequest(
                handle=data.handle.get_secret_value(),
                nonce=data.nonce.get_secret_value(),
                task_id=data.task_id,
                agent_id=data.agent_id,
                purpose=data.purpose,
            ),
        )
    except providers.BrokerError as err:
        raise _secret_error(err) from None
    return responses.JSONResponse(
        materialization.body(), headers=broker.NO_STORE_HEADERS
    )


@harness_router.post(
    '/executor/secret-resolutions/{resolution_id}/release',
    response_model=SecretResolutionReleased,
)
async def release_harness_secret_resolution(
    resolution_id: uuid.UUID,
    runner: harness_auth.Executor,
    service: secret_broker.Broker,
) -> SecretResolutionReleased:
    """Release a resolution of this runner and revoke its provider
    lease. Idempotent.

    Raises:
        401: ``invalid_executor_credential``.
        404: No such resolution of this runner.

    """
    try:
        row = await service.release(
            resolution_id,
            reason='released_by_executor',
            actor=f'runner:{runner["id"]}',
            runner_id=str(runner['id']),
        )
    except providers.BrokerError as err:
        raise _secret_error(err) from None
    return SecretResolutionReleased(
        resolution_id=row['id'],
        state=row['state'],
        revocation_state=row['revocation_state'],
    )


# --- Egress destinations (harness egress PRD) -------------------------

_EGRESS_AGENTS_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(o:Organization)
RETURN a.slug AS slug, o.slug AS organization, a.settings AS settings
"""


class _DestinationFields(pydantic.BaseModel):
    @pydantic.field_validator('cidrs', check_fields=False)
    @classmethod
    def _check_cidrs(cls, value: list[str] | None) -> list[str] | None:
        return harness_egress.check_cidrs(value) if value else value

    @pydantic.field_validator('hostnames', check_fields=False)
    @classmethod
    def _check_hostnames(cls, value: list[str] | None) -> list[str] | None:
        return harness_egress.check_hostnames(value) if value else value

    @pydantic.field_validator('ports', check_fields=False)
    @classmethod
    def _check_ports(
        cls, value: list[harness_egress.EgressPort] | None
    ) -> list[harness_egress.EgressPort] | None:
        return None if value is None else harness_egress.check_ports(value)


class EgressDestinationCreate(_DestinationFields):
    slug: models.EgressDestinationSlug
    name: str = pydantic.Field(min_length=1, max_length=200)
    description: str | None = None
    cidrs: list[str] = pydantic.Field(
        default=[],
        description=(
            f'1 to {harness_egress.MAX_CIDRS} IPv4 CIDRs inside the '
            'internal ranges. Not with hostnames.'
        ),
    )
    hostnames: list[str] = pydantic.Field(
        default=[],
        description=(
            f'1 to {harness_egress.MAX_HOSTNAMES} DNS names (at least one '
            'dot, no IP literal, no wildcard) that the egress proxy '
            'accepts. Stored as IDNA A-labels, lower case, without a '
            'trailing dot. Not with cidrs; ports must be 443/TCP.'
        ),
    )
    ports: list[harness_egress.EgressPort] = pydantic.Field(min_length=1)
    global_: bool = pydantic.Field(
        default=False,
        alias='global',
        description='Every chain gets the destination.',
    )
    organizations: list[str] = pydantic.Field(
        default=[],
        description=(
            'Organization slugs whose agents may get it. Empty means all. '
            'Not used when global.'
        ),
    )

    @pydantic.model_validator(mode='after')
    def _check_kind(self) -> typing.Self:
        harness_egress.check_kind(self.cidrs, self.hostnames, self.ports)
        return self


class EgressDestinationUpdate(_DestinationFields):
    """A change. The changed destination must still have CIDRs or host
    names, not both; send ``[]`` for the other one to change kind."""

    name: str | None = pydantic.Field(
        default=None, min_length=1, max_length=200
    )
    description: str | None = None
    cidrs: list[str] | None = None
    hostnames: list[str] | None = None
    ports: list[harness_egress.EgressPort] | None = None
    global_: bool | None = pydantic.Field(default=None, alias='global')
    organizations: list[str] | None = None


class EgressAgent(pydantic.BaseModel):
    organization_slug: str
    slug: str


class EgressDestinationResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True)

    slug: str
    name: str
    description: str | None = None
    cidrs: list[str]
    #: Empty for a CIDR destination.
    hostnames: list[str] = []
    ports: list[harness_egress.EgressPort]
    global_: bool = pydantic.Field(alias='global')
    organizations: list[str]
    #: Goes up on each change to ``cidrs``, ``hostnames``, or ``ports``.
    generation: int
    #: The generation whose policy the sync made. Claims give the
    #: destination only when it equals ``generation``. A host name
    #: destination needs no policy, so it always equals ``generation``.
    applied_generation: int | None = None
    pending: bool
    #: The agents that have the destination. Shown only to platform
    #: administrators.
    agents: list[EgressAgent] = []
    created_at: datetime.datetime
    updated_at: datetime.datetime


class EgressDestinationChange(pydantic.BaseModel):
    action: str
    actor: str
    before: dict[str, typing.Any] | None = None
    after: dict[str, typing.Any] | None = None
    created_at: datetime.datetime


class EgressSyncStatus(pydantic.BaseModel):
    #: ``None`` when the sync never reported.
    synced_at: datetime.datetime | None = None
    synced_by: str | None = None


class EgressSyncDestination(pydantic.BaseModel):
    slug: str
    generation: int
    cidrs: list[str]
    ports: list[harness_egress.EgressPort]
    deleted: bool


class EgressSyncState(pydantic.BaseModel):
    destinations: list[EgressSyncDestination]


class EgressApplied(pydantic.BaseModel):
    slug: models.EgressDestinationSlug
    generation: int = pydantic.Field(ge=1)


class EgressSyncReport(pydantic.BaseModel):
    #: Each live destination whose current generation has a policy.
    applied: list[EgressApplied] = pydantic.Field(default=[], max_length=1000)


async def _agents_by_destination(
    db: graph.Graph,
) -> dict[str, list[EgressAgent]]:
    """The agents that have each destination, by slug."""
    found: dict[str, list[EgressAgent]] = {}
    for record in await db.execute(
        _EGRESS_AGENTS_QUERY, {}, ['slug', 'organization', 'settings']
    ):
        settings = _settings(graph.parse_agtype(record['settings']))
        for slug in settings.egress_destinations:
            found.setdefault(slug, []).append(
                EgressAgent(
                    organization_slug=str(
                        graph.parse_agtype(record['organization'])
                    ),
                    slug=str(graph.parse_agtype(record['slug'])),
                )
            )
    return found


def _response(
    row: dict[str, typing.Any],
    org_slugs: dict[str, str],
    agents: list[EgressAgent],
) -> EgressDestinationResponse:
    return EgressDestinationResponse.model_validate(
        {
            **row,
            'global': row['is_global'],
            'organizations': sorted(
                org_slugs.get(str(org_id), str(org_id))
                for org_id in row['organization_ids']
            ),
            'pending': row['applied_generation'] != row['generation'],
            'agents': agents,
        }
    )


async def _responses(
    db: graph.Graph,
    rows: list[dict[str, typing.Any]],
    *,
    with_agents: bool,
) -> list[EgressDestinationResponse]:
    org_slugs = await organization_slugs(
        db, sorted({o for row in rows for o in row['organization_ids']})
    )
    agents = await _agents_by_destination(db) if with_agents else {}
    return [
        _response(row, org_slugs, agents.get(row['slug'], [])) for row in rows
    ]


def _not_found(slug: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=404, detail=f'Egress destination {slug!r} not found'
    )


def _port_limit(err: harness.EgressPortLimit) -> fastapi.HTTPException:
    return _unprocessable(
        f'More than {harness_egress.MAX_PORTS_PER_CIDR} port/protocol '
        f'pairs on CIDR {err} across all egress destinations'
    )


async def _require_pool_account(
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    store: harness.Store,
) -> permissions.AuthContext:
    """Return the caller when it is the service account of a pool.

    Raises:
        403: ``egress_sync_forbidden``.

    """
    account = auth.service_account
    pools = await store.pools()
    if account is None or not any(
        pool['service_account_id'] == account.id for pool in pools
    ):
        raise autonomous.forbidden(
            'egress_sync_forbidden',
            f'Principal {auth.principal_name!r} is not the service account '
            'of a runner pool.',
        )
    return auth


_Admin = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(_require_platform_admin),
]
_PoolAccount = typing.Annotated[
    permissions.AuthContext, fastapi.Depends(_require_pool_account)
]


@harness_router.get(
    '/egress-destinations', response_model=list[EgressDestinationResponse]
)
async def list_egress_destinations(
    db: graph.Pool,
    store: harness.Store,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    organization: typing.Annotated[
        str | None,
        fastapi.Query(
            description=(
                'The slug of an organization: only the destinations that '
                'its agents may get (not global).'
            )
        ),
    ] = None,
) -> list[EgressDestinationResponse]:
    """List the live egress destinations.

    A platform administrator sees every destination and the agents
    that have it. Every other caller needs ``agent:read`` and
    ``organization``, must be a member of it, and sees only the
    destinations that its agents may get.

    Raises:
        403: No ``agent:read``, or not a member.
        422: ``organization`` is missing.

    """
    if not auth.is_admin and organization is None:
        raise _unprocessable('organization is required')
    rows = await store.egress_destinations()
    if organization is not None:
        if auth.is_admin:
            org_ids = await _org_ids(db, [organization])
            org_id = org_ids[0]
        else:
            # check_member narrows auth.permissions to the organization.
            org_id = await organizations.check_member(organization, db, auth)
            if 'agent:read' not in auth.permissions:
                raise fastapi.HTTPException(
                    status_code=403,
                    detail='Permission denied: agent:read required',
                )
        rows = [
            row
            for row in rows
            if not row['is_global']
            and (
                not row['organization_ids']
                or org_id in row['organization_ids']
            )
        ]
    return await _responses(db, rows, with_agents=auth.is_admin)


@harness_router.post(
    '/egress-destinations',
    status_code=201,
    response_model=EgressDestinationResponse,
)
async def create_egress_destination(
    data: EgressDestinationCreate,
    db: graph.Pool,
    store: harness.Store,
    auth: _Admin,
) -> EgressDestinationResponse:
    """Create an egress destination. Claims give a CIDR destination
    after the egress sync makes its policy, and a host name destination
    at once.

    Raises:
        403: Not a platform administrator.
        409: ``egress_destination_exists``.
        422: A CIDR, host name, or port is not valid, both or neither
            of ``cidrs`` and ``hostnames``, a host name destination
            with a port other than 443/TCP, a CIDR gets more than 24
            port pairs, or an unknown organization.

    """
    values = {
        'slug': data.slug,
        'name': data.name,
        'description': data.description,
        'cidrs': data.cidrs,
        'hostnames': data.hostnames,
        'ports': [p.model_dump() for p in data.ports],
        'is_global': data.global_,
        'organization_ids': (
            [] if data.global_ else await _org_ids(db, data.organizations)
        ),
    }
    try:
        row = await store.create_egress_destination(
            values, auth.principal_name
        )
    except harness.EgressDestinationExists as err:
        raise _conflict(
            'egress_destination_exists',
            f'Egress destination {data.slug!r} exists',
        ) from err
    except harness.EgressPortLimit as err:
        raise _port_limit(err) from err
    return (await _responses(db, [row], with_agents=True))[0]


@harness_router.get(
    '/egress-destinations/{slug}', response_model=EgressDestinationResponse
)
async def get_egress_destination(
    slug: str, db: graph.Pool, store: harness.Store, _auth: _Admin
) -> EgressDestinationResponse:
    """Return an egress destination and the agents that have it.

    Raises:
        403: Not a platform administrator.
        404: No such live destination.

    """
    row = await store.egress_destination(slug)
    if row is None:
        raise _not_found(slug)
    return (await _responses(db, [row], with_agents=True))[0]


@harness_router.patch(
    '/egress-destinations/{slug}', response_model=EgressDestinationResponse
)
async def update_egress_destination(
    slug: str,
    data: EgressDestinationUpdate,
    db: graph.Pool,
    store: harness.Store,
    auth: _Admin,
) -> EgressDestinationResponse:
    """Change an egress destination.

    A change to ``cidrs``, ``hostnames``, or ``ports`` starts a new
    generation: new chains do not get a CIDR destination until the
    sync applies it, and get a host name destination at once. Running
    chains keep the generation that they have.

    Raises:
        403: Not a platform administrator.
        404: No such live destination.
        422: A CIDR, host name, or port is not valid, the changed
            destination has both or neither of ``cidrs`` and
            ``hostnames``, a host name destination with a port other
            than 443/TCP, a CIDR gets more than 24 port pairs, or an
            unknown organization.

    """
    changes: dict[str, typing.Any] = {}
    fields = data.model_fields_set
    if data.name is not None:
        changes['name'] = data.name
    if 'description' in fields:
        changes['description'] = data.description
    if data.cidrs is not None:
        changes['cidrs'] = data.cidrs
    if data.hostnames is not None:
        changes['hostnames'] = data.hostnames
    if data.ports is not None:
        changes['ports'] = [p.model_dump() for p in data.ports]
    if data.global_ is not None:
        changes['is_global'] = data.global_
    if data.organizations is not None:
        changes['organization_ids'] = await _org_ids(db, data.organizations)
    if changes.get('is_global'):
        changes['organization_ids'] = []
        agents = (await _agents_by_destination(db)).get(slug)
        if agents:
            # An agent may not name a global destination; the agent
            # editor could not save it again.
            raise _conflict(
                'egress_destination_in_use',
                f'Egress destination {slug!r} is used by agents: '
                + ', '.join(f'{a.organization_slug}/{a.slug}' for a in agents),
            )
    try:
        row = await store.update_egress_destination(
            slug, changes, auth.principal_name
        )
    except harness.EgressPortLimit as err:
        raise _port_limit(err) from err
    except ValueError as err:
        raise _unprocessable(str(err)) from err
    if row is None:
        raise _not_found(slug)
    return (await _responses(db, [row], with_agents=True))[0]


@harness_router.delete('/egress-destinations/{slug}', status_code=204)
async def delete_egress_destination(
    slug: str, db: graph.Pool, store: harness.Store, auth: _Admin
) -> None:
    """Delete an egress destination. New chains stop getting it at
    once. Running chains keep it until they end; to stop them, delete
    their runner pods.

    Raises:
        403: Not a platform administrator.
        404: No such live destination.
        409: ``egress_destination_in_use``: agents have it.

    """
    agents = (await _agents_by_destination(db)).get(slug)
    if agents:
        raise _conflict(
            'egress_destination_in_use',
            f'Egress destination {slug!r} is used by agents: '
            + ', '.join(f'{a.organization_slug}/{a.slug}' for a in agents),
        )
    if not await store.delete_egress_destination(slug, auth.principal_name):
        raise _not_found(slug)


@harness_router.get(
    '/egress-destinations/{slug}/changes',
    response_model=list[EgressDestinationChange],
)
async def list_egress_destination_changes(
    slug: str,
    store: harness.Store,
    _auth: _Admin,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=500)] = 100,
) -> list[dict[str, typing.Any]]:
    """The audit trail of an egress destination, the newest first.

    Raises:
        403: Not a platform administrator.

    """
    return await store.egress_changes(slug, limit)


@harness_router.get('/egress-sync/status', response_model=EgressSyncStatus)
async def egress_sync_status(
    store: harness.Store, _auth: _Admin
) -> EgressSyncStatus:
    """The time of the last report of the egress sync.

    Raises:
        403: Not a platform administrator.

    """
    row = await store.egress_sync_status()
    return EgressSyncStatus.model_validate(row or {})


@harness_router.get('/egress-sync', response_model=EgressSyncState)
async def read_egress_sync_state(
    store: harness.Store, _auth: _PoolAccount
) -> EgressSyncState:
    """Every CIDR egress destination with its current generation, the
    deleted ones too, for ``imbi-harness egress-sync``. A host name
    destination needs no policy, so it is not in the list, and the sync
    deletes the policies of a destination that changed to host names.

    Raises:
        403: ``egress_sync_forbidden``: not the service account of a
            runner pool.

    """
    return EgressSyncState(
        destinations=[
            EgressSyncDestination.model_validate(
                {**row, 'deleted': row['deleted_at'] is not None}
            )
            for row in await store.egress_destinations(deleted=True)
            if not row['hostnames']
        ]
    )


@harness_router.put('/egress-sync', status_code=204)
async def report_egress_sync(
    data: EgressSyncReport, store: harness.Store, auth: _PoolAccount
) -> None:
    """Report a round of the egress sync: the generations whose
    ClusterNetworkPolicy exists. A stale generation changes nothing.

    Raises:
        403: ``egress_sync_forbidden``: not the service account of a
            runner pool.

    """
    await store.report_egress_sync(
        {a.slug: a.generation for a in data.applied}, auth.principal_name
    )
