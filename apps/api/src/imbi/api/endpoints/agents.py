"""Agent definition endpoints.

Agents are scoped to an organization and owned by a team. Only the
definition is stored; nothing runs an agent yet. The prompt CMS owns
the model and the model parameters: an agent names its prompt with
``prompt_ref`` (``namespace/slug@label``) and records the prompt
version that its configuration uses in ``prompt_version``.

Each write that changes the configuration (create, PUT, PATCH,
restore) writes one immutable :class:`~imbi.common.models.AgentVersion`
and sets ``Agent.version`` to its number. A write that changes only
``enabled``, or that changes nothing, does not write a version. A
restore also moves the prompt label back to the recorded prompt
version, so the system prompt and the model come back too.

Each agent is its own service principal (ADR 0020): a
``ServiceAccount`` that is ``MEMBER_OF`` the organization, with an
``ACTS_AS`` edge from the agent. It is made with the agent and deleted
with it. Its slug is the slugified agent name, and its membership has
the ``developer`` role.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``), because the ``agent:*`` permissions are not scoped to
an organization: see :mod:`imbi.api.auth.organizations`.
"""

import asyncio
import datetime
import json
import logging
import typing

import fastapi
import nanoid
import psycopg.errors
import pydantic
import slugify

from imbi.api import agent_tools, harness, secret_broker, teams, workflows
from imbi.api import tags as org_tags
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints import documents, prompts
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.harness import platform
from imbi.api.llm import prompted
from imbi.api.llm.dependencies import InjectAnthropicClient
from imbi.api.scoring import OptionalValkeyClient
from imbi.common import graph, models, relational
from imbi.common import patch as json_patch
from imbi.common.graph import cypher as graph_cypher
from imbi.common.llm import AnthropicClient
from imbi.common.prompts import resolve as prompt_resolve
from imbi.common.prompts import system as system_prompts

LOGGER = logging.getLogger(__name__)

agents_router = fastapi.APIRouter(
    tags=['Agents'],
)

#: The prompt CMS namespace that holds the prompts the UI makes for
#: agents (``agents/<slug>``). Restore moves labels only in it.
AGENT_PROMPT_NAMESPACE = 'agents'

#: The tool configuration of an agent, by tool key.
AgentTools = dict[models.AgentToolKey, models.AgentToolConfig]


def _check_subagents(
    value: list[models.AgentSubagent],
) -> list[models.AgentSubagent]:
    """Make sure that no target agent is in the list two times."""
    seen: set[str] = set()
    duplicates_found: set[str] = set()
    for item in value:
        if item.agent_id in seen:
            duplicates_found.add(item.agent_id)
        seen.add(item.agent_id)
    duplicates = sorted(duplicates_found)
    if duplicates:
        raise ValueError(f'Duplicate subagent id(s): {duplicates!r}')
    return value


#: The agents that an agent can delegate to, in order.
AgentSubagents = typing.Annotated[
    list[models.AgentSubagent], pydantic.AfterValidator(_check_subagents)
]

_READONLY_PATHS: frozenset[str] = frozenset(
    [
        '/id',
        '/organization',
        '/version',
        '/created_at',
        '/updated_at',
        '/updated_by',
        '/last_version_at',
        '/created_by',
    ]
)


def _check_prompt_ref(value: str | None) -> str | None:
    """Make sure that ``value`` parses as a prompt CMS reference.

    The prompt does not have to exist.
    """
    if value is not None:
        try:
            prompt_resolve.parse_ref(value)
        except prompt_resolve.InvalidRef as e:
            raise ValueError(str(e)) from e
    return value


PromptRef = typing.Annotated[
    str | None, pydantic.AfterValidator(_check_prompt_ref)
]


# --- Schemas -----------------------------------------------------------

#: The ``move_prompt_label`` field of a create, a PUT, and a PATCH (#1450).
MOVE_PROMPT_LABEL: bool = pydantic.Field(
    default=False,
    description=(
        'Move the label of prompt_ref to prompt_version in the same '
        'transaction as the agent write. Needs prompt:promote, or '
        'agent:write for an agents/<org>. prompt.'
    ),
)


# The ``Agent`` prefix keeps this schema name unique in the OpenAPI
# document. Other endpoints have a different ``TeamRef``.
class AgentTeamRef(pydantic.BaseModel):
    name: str
    slug: str


class OrganizationRef(pydantic.BaseModel):
    name: str
    slug: str


class AgentSnapshot(pydantic.BaseModel):
    """The editable configuration of an agent, as a version stores it.

    ``team`` is a team slug and ``tags`` are tag slugs in sort order,
    so two snapshots of the same configuration compare equal.
    """

    model_config = pydantic.ConfigDict(extra='ignore')

    name: str
    slug: str
    description: str | None = None
    icon: str | None = None
    team: str
    tags: list[str] = []
    slack_channel: str | None = None
    prompt_ref: str | None = None
    prompt_version: int | None = pydantic.Field(default=None, gt=0)
    settings: models.AgentSettings = pydantic.Field(
        default_factory=models.AgentSettings
    )
    tools: AgentTools = {}
    subagents: list[models.AgentSubagent] = []


class AgentWrite(pydantic.BaseModel):
    """The full agent document that a create or a JSON Patch gives.

    A model writes the description (see :func:`_describe`), so a
    sent description is ignored.
    """

    name: str = pydantic.Field(min_length=1)
    slug: str = pydantic.Field(min_length=1)
    icon: pydantic.HttpUrl | str | None = None
    team: str = pydantic.Field(
        min_length=1, description='Slug of the owner team in the org.'
    )
    tags: list[str] = pydantic.Field(
        default=[],
        description='Tag slugs to attach. Must already exist in the org.',
    )
    enabled: bool = True
    slack_channel: str | None = None
    prompt_ref: PromptRef = pydantic.Field(
        default=None,
        description='Prompt CMS reference: namespace/slug@label.',
    )
    prompt_version: int | None = pydantic.Field(
        default=None,
        gt=0,
        description='The prompt CMS version that the agent uses.',
    )
    settings: models.AgentSettings = pydantic.Field(
        default_factory=models.AgentSettings
    )
    tools: AgentTools = pydantic.Field(
        default={},
        description=(
            'The tools that the agent can use, by tool key '
            '(<server slug>.<tool name>). A tool that is not in the map '
            'is off, except the default tools that the tool catalog marks '
            'with default: true; they are on for every agent, and an '
            'entry sets their configuration. builtin.Skill and '
            'builtin.Agent turn on those '
            'Claude Code built-in tools. Environment slugs must exist in '
            'the org.'
        ),
    )
    subagents: AgentSubagents = pydantic.Field(
        default=[],
        description=(
            'The agents that this agent can delegate to, in order, by '
            'agent id. Each must be another agent in the org.'
        ),
    )
    version_summary: str | None = pydantic.Field(
        default=None,
        description='Note for the version that this write creates.',
    )
    move_prompt_label: bool = MOVE_PROMPT_LABEL


class AgentCreate(AgentWrite):
    pass


class AgentUpdate(pydantic.BaseModel):
    """A whole-or-partial replace. Fields that are not set stay."""

    name: str | None = pydantic.Field(default=None, min_length=1)
    slug: str | None = pydantic.Field(default=None, min_length=1)
    icon: pydantic.HttpUrl | str | None = None
    team: str | None = pydantic.Field(default=None, min_length=1)
    tags: list[str] | None = None
    enabled: bool | None = None
    slack_channel: str | None = None
    prompt_ref: PromptRef = None
    prompt_version: int | None = pydantic.Field(default=None, gt=0)
    settings: models.AgentSettings | None = None
    tools: AgentTools | None = None
    subagents: AgentSubagents | None = None
    version_summary: str | None = None
    move_prompt_label: bool = MOVE_PROMPT_LABEL


class AgentSubagentRef(pydantic.BaseModel):
    """A subagent of an agent, with the target agent's details."""

    agent_id: str
    slug: str
    name: str
    icon: str | None = None
    version: int
    tool_count: int
    instructions: str = ''


class AgentResponse(pydantic.BaseModel):
    id: str
    name: str
    slug: str
    description: str | None = None
    icon: str | None = None
    team: AgentTeamRef | None = None
    tags: list[org_tags.TagRef] = []
    enabled: bool = True
    slack_channel: str | None = None
    prompt_ref: str | None = None
    prompt_version: int | None = None
    settings: models.AgentSettings = pydantic.Field(
        default_factory=models.AgentSettings
    )
    tools: AgentTools = {}
    #: A target agent that no longer exists is not in the list.
    subagents: list[AgentSubagentRef] = []
    version: int
    created_at: datetime.datetime
    updated_at: datetime.datetime | None = None
    #: The principal that wrote the newest version.
    updated_by: str | None = None
    #: When the newest version was written.
    last_version_at: datetime.datetime | None = None
    #: The principal that wrote the first version.
    created_by: str | None = None
    #: The slug of the service account the agent acts as. ``None``
    #: when the agent has no service account yet.
    service_account_slug: str | None = None
    organization: OrganizationRef
    #: Whether the caller starred the agent. Set only by the list.
    starred: bool = False


class AgentVersionResponse(pydantic.BaseModel):
    n: int
    summary: str | None = None
    snapshot: AgentSnapshot
    created_by: str
    created_at: datetime.datetime


# --- Queries -----------------------------------------------------------

#: Every agent query ends with this tail. The newest version is found
#: with ``max()`` and then matched back, because Apache AGE loses an
#: ``ORDER BY`` in a ``WITH`` before an aggregation. The service
#: account is found the same way, in the order of
#: ``_SERVICE_ACCOUNT_QUERY``.
_AGENT_TAIL: typing.LiteralString = """
    OPTIONAL MATCH (v:AgentVersion)-[:VERSION_OF]->(a)
    WITH a, o, max(v.n) AS latest
    OPTIONAL MATCH (lv:AgentVersion)-[:VERSION_OF]->(a)
    WHERE lv.n = latest
    OPTIONAL MATCH (fv:AgentVersion {{n: 1}})-[:VERSION_OF]->(a)
    OPTIONAL MATCH (a)-[:OWNED_BY]->(t:Team)
    OPTIONAL MATCH (a)-[:TAGGED_WITH]->(tag:Tag)
    WITH a, o, t, lv, fv, latest,
         collect(CASE WHEN tag IS NOT NULL
                      THEN tag{{.name, .slug, .color}}
                      END) AS raw_tags
    OPTIONAL MATCH (a)-[:ACTS_AS]->(sa:ServiceAccount)
    WITH a, o, t, lv, fv, latest, raw_tags, min(sa.created_at) AS sa_at
    OPTIONAL MATCH (a)-[:ACTS_AS]->(sa:ServiceAccount)
    WHERE sa.created_at = sa_at
    WITH a, o, t, lv, fv, latest, raw_tags, min(sa.id) AS sa_id
    OPTIONAL MATCH (a)-[:ACTS_AS]->(sa:ServiceAccount)
    WHERE sa.id = sa_id
    WITH a, o, t, lv, fv, latest, raw_tags, sa.slug AS sa_slug
    RETURN a, o, t, raw_tags AS tags, latest,
           lv.created_by AS updated_by,
           lv.created_at AS last_version_at,
           fv.created_by AS created_by,
           sa_slug AS service_account_slug
"""

_COLUMNS = [
    'a',
    'o',
    't',
    'tags',
    'latest',
    'updated_by',
    'last_version_at',
    'created_by',
    'service_account_slug',
]

_GET_QUERY: typing.LiteralString = (
    """
    MATCH (a:Agent {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    + _AGENT_TAIL
)

_LIST_QUERY: typing.LiteralString = (
    """
    MATCH (a:Agent)-[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    + _AGENT_TAIL
)

# Per-user stars: ``(:User)-[:STARRED {at}]->(:Agent)``, as for
# projects. ``WHERE`` matches (not the map form) use the indexes.
# AGE has no ``ON CREATE SET``; ``coalesce`` keeps the first timestamp.
_STAR_QUERY: typing.LiteralString = """
MATCH (me:User),
      (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE me.email = {principal} AND a.slug = {slug}
MERGE (me)-[s:STARRED]->(a)
SET s.at = coalesce(s.at, {now})
RETURN a.id AS id
"""

_UNSTAR_QUERY: typing.LiteralString = """
MATCH (me:User)-[s:STARRED]->(a:Agent)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE me.email = {principal} AND a.slug = {slug}
DELETE s
"""

_STARRED_QUERY: typing.LiteralString = """
MATCH (me:User)-[:STARRED]->(a:Agent)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE me.email = {principal}
RETURN a.id AS id
"""

_SLUG_TAKEN_QUERY: typing.LiteralString = """
MATCH (a:Agent {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN a.id AS id
"""

_DETACH_TEAM_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})-[r:OWNED_BY]->(:Team)
DELETE r
RETURN count(r) AS removed
"""

_ATTACH_TEAM_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}}), (t:Team {{id: {team_id}}})
CREATE (a)-[:OWNED_BY]->(t)
RETURN t.id AS team_id
"""

_ENVIRONMENTS_FOUND_QUERY: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
UNWIND {slugs} AS env_slug
OPTIONAL MATCH (e:Environment {{slug: env_slug}})-[:BELONGS_TO]->(o)
RETURN env_slug, e IS NOT NULL AS found
"""

_SUBAGENTS_FOUND_QUERY: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
UNWIND {ids} AS agent_id
OPTIONAL MATCH (s:Agent {{id: agent_id}})-[:BELONGS_TO]->(o)
RETURN agent_id, s
"""

_DELEGATORS_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE a.id <> {id}
RETURN a.name AS name, a.slug AS slug, a.subagents AS subagents
"""

#: Binds an agent to ``n``, for :mod:`imbi.api.tags`.
_AGENT_NODE: typing.LiteralString = 'MATCH (n:Agent {{id: {id}}})'

_VERSIONS_QUERY: typing.LiteralString = """
MATCH (v:AgentVersion)-[:VERSION_OF]->(:Agent {{id: {id}}})
RETURN v
"""

_VERSION_QUERY: typing.LiteralString = """
MATCH (v:AgentVersion {{agent_id: {id}, n: {n}}})
      -[:VERSION_OF]->(:Agent {{id: {id}}})
RETURN v
"""

_DELETE_VERSIONS_QUERY: typing.LiteralString = """
MATCH (v:AgentVersion)-[:VERSION_OF]->(:Agent {{id: {id}}})
DETACH DELETE v
"""

#: Deletes the agent, its service account, and the credentials of
#: the service account.
_DELETE_AGENT_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
OPTIONAL MATCH (a)-[:ACTS_AS]->(s:ServiceAccount)
OPTIONAL MATCH (s)<-[:OWNED_BY]-(c)
DETACH DELETE c, s, a
RETURN 1 AS deleted
"""

#: Makes the service account of agent ``a`` in organization ``o``,
#: which owns it.
_CREATE_SERVICE_ACCOUNT: typing.LiteralString = """
CREATE (s:ServiceAccount {{id: {sa_id}, slug: {sa_slug}, org_id: o.id,
                          display_name: {sa_display_name},
                          description: {sa_description},
                          is_active: true, created_at: {sa_created_at}}})
CREATE (s)-[:MEMBER_OF {{role: 'developer'}}]->(o)
CREATE (a)-[:ACTS_AS]->(s)
"""

_SA_SLUG_TAKEN_QUERY: typing.LiteralString = """
MATCH (s:ServiceAccount {{slug: {slug}}})
RETURN s.id AS id
"""

# A rename during concurrent lazy creation can give an agent two
# accounts. The order makes all later calls use the same one.
_SERVICE_ACCOUNT_QUERY: typing.LiteralString = """
MATCH (:Agent {{id: {id}}})-[:ACTS_AS]->(s:ServiceAccount)
RETURN s.id AS id
ORDER BY s.created_at, s.id
LIMIT 1
"""

_AGENT_ACCOUNT_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent {{id: {id}}})
OPTIONAL MATCH (a)-[:ACTS_AS]->(s:ServiceAccount)
RETURN a.name AS name, s.slug AS slug
ORDER BY s.created_at, s.id
LIMIT 1
"""

_ENSURE_SERVICE_ACCOUNT_QUERY: typing.LiteralString = (
    """
    MATCH (a:Agent {{id: {id}}})-[:BELONGS_TO]->(o:Organization)
    """
    + _CREATE_SERVICE_ACCOUNT
    + """
    RETURN s.id AS id
    """
)


# --- Helpers -----------------------------------------------------------


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _props(raw: typing.Any) -> dict[str, typing.Any] | None:
    """Return an agtype vertex's properties, or ``None`` for a null."""
    parsed: typing.Any = graph.parse_agtype(raw)
    if not isinstance(parsed, dict):
        return None
    return typing.cast('dict[str, typing.Any]', parsed)


async def _service_account_params(
    execute: graph.CypherExecute, agent_id: str, name: str
) -> dict[str, typing.Any]:
    """Return the parameters of :data:`_CREATE_SERVICE_ACCOUNT`.

    The slug is the slugified agent name. Service account slugs are
    unique across all organizations, so when another service account
    has that slug, the agent id is added to it. The agent id is also
    added when the name gives an empty slug, or a slug in the ``imbi-``
    namespace of the internal service accounts. Seeding adopts an
    existing account with an internal slug, so an agent must not have
    one: a slug that still starts with ``imbi-`` gets an ``agent-``
    prefix.
    """
    slug = slugify.slugify(name)
    if (
        not slug
        or slug.startswith('imbi-')
        or await execute(_SA_SLUG_TAKEN_QUERY, {'slug': slug}, ['id'])
    ):
        slug = slugify.slugify(f'{name} {agent_id}')
    if slug.startswith('imbi-'):
        slug = slugify.slugify(f'agent {slug}')
    return {
        'sa_id': nanoid.generate(),
        'sa_slug': slug,
        'sa_display_name': name,
        'sa_description': f'Service principal of the agent {name!r}',
        'sa_created_at': _now(),
    }


async def service_account_slug(db: graph.Graph, agent_id: str) -> str | None:
    """Return the slug of the agent's service account, and make the
    account when the agent has none. ``None``: no such agent."""
    params, columns = {'id': agent_id}, ['name', 'slug']
    records = await db.execute(_AGENT_ACCOUNT_SLUG_QUERY, params, columns)
    if records and not graph.parse_agtype(records[0]['slug']):
        name = str(graph.parse_agtype(records[0]['name']))
        await ensure_service_account(db, agent_id, name)
        records = await db.execute(_AGENT_ACCOUNT_SLUG_QUERY, params, columns)
    return str(graph.parse_agtype(records[0]['slug'])) if records else None


async def ensure_service_account(
    db: graph.Graph, agent_id: str, name: str
) -> str:
    """Return the id of the agent's service account.

    Make the service account when the agent has none. Agents made before
    service accounts existed get one here, so no backfill is necessary.

    The read, the slug check, and the create run in one transaction
    under an advisory lock on the agent id. Thus two concurrent calls
    for one agent cannot both make an account: the second call waits,
    then reads the account of the first.
    """

    async def ensure(
        execute: graph.CypherExecute,
    ) -> list[dict[str, typing.Any]]:
        """Read or make the service account under the lock.

        Read again first: a concurrent call can have made the account
        after the fast path read.
        """
        records = await execute(
            _SERVICE_ACCOUNT_QUERY, {'id': agent_id}, ['id']
        )
        if records:
            return records
        params = await _service_account_params(execute, agent_id, name)
        # Empty when the agent does not exist.
        return await execute(
            _ENSURE_SERVICE_ACCOUNT_QUERY, {'id': agent_id, **params}, ['id']
        )

    # Fast path without the lock: most agents have an account.
    records = await db.execute(
        _SERVICE_ACCOUNT_QUERY, {'id': agent_id}, ['id']
    )
    if not records:
        for attempt in range(3):
            try:
                records = await db.locked(
                    f'agent-service-account:{agent_id}', ensure
                )
                break
            except psycopg.errors.UniqueViolation as exc:
                # A concurrent request for another agent took the slug
                # first. Try again.
                if attempt == 2:
                    raise fastapi.HTTPException(
                        status_code=409,
                        detail=f'Service account slug for {name!r} is in use',
                    ) from exc
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Agent {name!r} not found'
        )
    return str(graph.parse_agtype(records[0]['id']))


def _not_found(slug: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=404, detail=f'Agent with slug {slug!r} not found'
    )


def _unprocessable(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=422, detail=detail)


def _settings_json(settings: models.AgentSettings) -> str:
    """Store settings as a JSON string, as Apache AGE needs."""
    return json.dumps(settings.model_dump(mode='json'))


def _tools_json(tools: AgentTools) -> str:
    """Store the tools as a JSON string, as Apache AGE needs."""
    return json.dumps(
        {
            key: config.model_dump(mode='json')
            for key, config in sorted(tools.items())
        }
    )


def _subagents_json(subagents: list[models.AgentSubagent]) -> str:
    """Store the subagents as a JSON string, as Apache AGE needs."""
    return json.dumps([item.model_dump(mode='json') for item in subagents])


def _json_value(value: typing.Any) -> typing.Any:
    return json.loads(value) if isinstance(value, str) else value


def stored_subagents(value: typing.Any) -> list[models.AgentSubagent]:
    """Parse the stored subagents of an agent."""
    return pydantic.TypeAdapter(list[models.AgentSubagent]).validate_python(
        _json_value(value) or []
    )


def _subagent_ref(
    item: models.AgentSubagent, target: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Build an :class:`AgentSubagentRef` payload."""
    tools: dict[str, typing.Any] = _json_value(target.get('tools')) or {}
    return {
        'agent_id': item.agent_id,
        'slug': str(target.get('slug', '')),
        'name': str(target.get('name', '')),
        'icon': None if target.get('icon') is None else str(target['icon']),
        'version': int(target.get('version') or 1),
        'tool_count': len(tools),
        'instructions': item.instructions,
    }


def _resolve_subagents(
    agent: dict[str, typing.Any], targets: dict[str, dict[str, typing.Any]]
) -> None:
    """Set ``subagents`` in a response payload from ``targets``.

    ``targets`` holds agent properties by id. A target that is not in
    it no longer exists and is not in the response.
    """
    agent['subagents'] = [
        _subagent_ref(item, targets[item.agent_id])
        for item in agent['_subagents']
        if item.agent_id in targets
    ]


async def _find_subagents(
    db: graph.Pool, org_slug: str, ids: list[str]
) -> dict[str, dict[str, typing.Any]]:
    """Return the agents of the org that have one of ``ids``, by id."""
    if not ids:
        return {}
    records = await db.execute(
        _SUBAGENTS_FOUND_QUERY,
        {'org_slug': org_slug, 'ids': sorted(set(ids))},
        ['agent_id', 's'],
    )
    found: dict[str, dict[str, typing.Any]] = {}
    for record in records:
        props = _props(record['s'])
        if props is not None:
            found[str(graph.parse_agtype(record['agent_id']))] = props
    return found


def _delegators_of(
    agents: list[dict[str, typing.Any]], ref: str
) -> list[dict[str, typing.Any]]:
    """Return the agents that list the agent with id or slug ``ref``
    as a subagent. An unknown agent has none."""
    target = next(
        (str(a['id']) for a in agents if ref in (str(a['id']), a['slug'])),
        None,
    )
    if target is None:
        return []
    found: list[dict[str, typing.Any]] = []
    for agent in agents:
        stored: list[models.AgentSubagent] = agent['_subagents']
        if any(item.agent_id == target for item in stored):
            found.append(agent)
    return found


def _parse_row(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Build an :class:`AgentResponse` payload from one graph row."""
    agent = _props(record['a']) or {}
    org = _props(record['o']) or {}
    team = _props(record['t'])
    tags = org_tags.parse_refs(graph.parse_agtype(record['tags']))
    tags.sort(key=lambda t: str(t['slug']))
    latest = graph.parse_agtype(record['latest'])
    return {
        **agent,
        'icon': None if agent.get('icon') is None else str(agent['icon']),
        'team': (
            None
            if team is None
            else {
                'name': str(team.get('name', '')),
                'slug': str(team.get('slug', '')),
            }
        ),
        'tags': tags,
        'settings': _json_value(agent.get('settings')) or {},
        'tools': _json_value(agent.get('tools')) or {},
        # The caller sets the response list from these.
        'subagents': [],
        '_subagents': stored_subagents(agent.get('subagents')),
        'version': agent.get('version') or latest or 1,
        'updated_by': graph.parse_agtype(record['updated_by']),
        'last_version_at': graph.parse_agtype(record['last_version_at']),
        'created_by': graph.parse_agtype(record['created_by']),
        'service_account_slug': graph.parse_agtype(
            record['service_account_slug']
        ),
        'organization': {
            'name': str(org.get('name', '')),
            'slug': str(org.get('slug', '')),
        },
        # Kept for the version writer; not part of the response model.
        '_latest': int(latest) if latest else 0,
    }


async def _fetch_agent(
    db: graph.Pool, org_slug: str, slug: str
) -> dict[str, typing.Any]:
    """Read one agent, or raise 404."""
    records = await db.execute(
        _GET_QUERY, {'slug': slug, 'org_slug': org_slug}, _COLUMNS
    )
    if not records:
        raise _not_found(slug)
    agent = _parse_row(records[0])
    stored: list[models.AgentSubagent] = agent['_subagents']
    _resolve_subagents(
        agent,
        await _find_subagents(db, org_slug, [s.agent_id for s in stored]),
    )
    return agent


def _snapshot_of(agent: dict[str, typing.Any]) -> AgentSnapshot:
    """Build the snapshot of the configuration that is stored now."""
    team = typing.cast('dict[str, typing.Any] | None', agent.get('team'))
    tags = typing.cast('list[dict[str, typing.Any]]', agent.get('tags', []))
    return AgentSnapshot(
        name=agent['name'],
        slug=agent['slug'],
        description=agent.get('description'),
        icon=agent.get('icon'),
        team=str(team['slug']) if team else '',
        tags=sorted(str(t['slug']) for t in tags),
        slack_channel=agent.get('slack_channel'),
        prompt_ref=agent.get('prompt_ref'),
        prompt_version=agent.get('prompt_version'),
        settings=models.AgentSettings.model_validate(
            agent.get('settings') or {}
        ),
        tools=pydantic.TypeAdapter(AgentTools).validate_python(
            agent.get('tools') or {}
        ),
        subagents=agent.get('_subagents') or [],
    )


def _snapshot_from(data: AgentWrite) -> AgentSnapshot:
    """Build a snapshot from a validated request document."""
    return AgentSnapshot(
        name=data.name,
        slug=data.slug,
        icon=None if data.icon is None else str(data.icon),
        team=data.team,
        tags=sorted(dict.fromkeys(data.tags)),
        slack_channel=data.slack_channel,
        prompt_ref=data.prompt_ref,
        prompt_version=data.prompt_version,
        settings=data.settings,
        tools=data.tools,
        subagents=data.subagents,
    )


def _current_document(agent: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Return the agent as an :class:`AgentWrite` document."""
    snapshot = _snapshot_of(agent)
    return {
        **snapshot.model_dump(mode='json'),
        'enabled': bool(agent.get('enabled', True)),
        'version_summary': None,
    }


def _description_inputs(snapshot: AgentSnapshot) -> tuple[typing.Any, ...]:
    """Return the parts of the configuration that the description
    reads: the name, the system prompt, the tools, and the subagents.
    """
    return (
        snapshot.name,
        snapshot.prompt_ref,
        snapshot.prompt_version,
        sorted(snapshot.tools),
        snapshot.subagents,
    )


async def _prompt_version(
    db: graph.Pool, org_id: str, snapshot: AgentSnapshot
) -> models.PromptVersion | None:
    """Return the prompt version that the agent in ``org_id`` uses:
    ``prompt_version``
    of the prompt that ``prompt_ref`` names, or the version of its
    label when the agent has no ``prompt_version``. ``None`` when the
    agent has no prompt or it is not found.
    """
    if snapshot.prompt_ref is None:
        return None
    ref = snapshot.prompt_ref
    if snapshot.prompt_version is not None:
        ref = f'{ref.partition("@")[0]}@{snapshot.prompt_version}'
    try:
        _prompt, version, _label = await prompt_resolve.resolve(
            db, ref, org_id=org_id
        )
    except prompt_resolve.PromptError:
        return None
    return version


async def _describe(
    db: graph.Pool,
    anthropic: AnthropicClient,
    org_id: str,
    org_slug: str,
    target: AgentSnapshot,
    current: AgentSnapshot | None,
    auth: permissions.AuthContext,
) -> str | None:
    """Return the description of ``target``, that a model writes with
    the ``imbi-api/agent-description`` prompt.

    The model writes it when the name, the system prompt, the tools, or
    the subagents change, or when the description is empty. Otherwise,
    and when no model answers or the agent has no system prompt, tools,
    or subagents, the description of ``current`` is kept. Subagent ids
    are sent as agent names.
    """
    kept = current.description if current else None
    if not anthropic.available:
        return kept
    if kept and _description_inputs(target) == _description_inputs(
        typing.cast('AgentSnapshot', current)
    ):
        return kept
    version, found = await asyncio.gather(
        _prompt_version(db, org_id, target),
        _find_subagents(db, org_slug, [s.agent_id for s in target.subagents]),
    )
    system = version.system if version else ''
    if not (system or target.tools or target.subagents):
        return kept
    sent = {
        'name': target.name,
        'system_prompt': system,
        'tools': sorted(target.tools),
        'subagents': [
            {
                'name': str(found[s.agent_id].get('name', '')),
                'instructions': s.instructions,
            }
            for s in target.subagents
            if s.agent_id in found
        ],
    }
    text = await prompted.describe(
        db,
        anthropic,
        system_prompts.AGENT_DESCRIPTION,
        sent,
        kept or '',
        auth,
        org_id=org_id,
    )
    return text or kept


def _slug_taken_detail(slug: str) -> str:
    return f'Agent with slug {slug!r} already exists'


async def _assert_slug_free(db: graph.Pool, org_slug: str, slug: str) -> None:
    """Raise 409 when the org has an agent with ``slug``.

    This check gives a fast, clear error. It is not sufficient by
    itself, because two concurrent requests can both pass it. The
    ``(org_id, slug)`` unique index stops the second write.
    """
    records = await db.execute(
        _SLUG_TAKEN_QUERY, {'slug': slug, 'org_slug': org_slug}, ['id']
    )
    if records:
        raise fastapi.HTTPException(
            status_code=409, detail=_slug_taken_detail(slug)
        )


async def _team_id(db: graph.Pool, org_id: str, team_slug: str) -> str:
    """Return the id of a team in the org, or raise 422."""
    found = await teams.ids_by_slug(db, org_id, [team_slug])
    if team_slug not in found:
        raise _unprocessable(f'Team {team_slug!r} not found')
    return found[team_slug]


async def _check_model_teams(
    db: graph.Pool,
    org_id: str,
    snapshot: AgentSnapshot,
    team_id: str | None,
) -> None:
    """Refuse a restricted model that the owner team may not use (#788).

    The model comes from the prompt version of the agent. Without
    ``prompt_version``, a task renders no prompt and the runner uses its
    own model, so there is nothing to check. A prompt that does not
    exist yet has no model to check. Without ``team_id``, the id of
    ``snapshot.team`` is read only for a restricted model.

    Raises:
        prompt_resolve.ModelNotAllowed: 403 ``model_not_allowed``.

    """
    if snapshot.prompt_version is None:
        return
    version = await _prompt_version(db, org_id, snapshot)
    if version is None or version.model is None:
        return
    info = await prompt_resolve.model_info(db, version.model, org_ids=[org_id])
    if info is None or info.access_scope != 'restricted':
        return
    await prompt_resolve.check_model_teams(
        db,
        version.model,
        f'The model {version.model!r} is restricted to teams that do not '
        f'include {snapshot.team!r}',
        org_ids=[org_id],
        team_id=team_id or await _team_id(db, org_id, snapshot.team),
    )


def _check_builtin_tools(tools: AgentTools) -> None:
    """Raise 422 for a ``builtin.*`` key that is not an opt-in tool.

    The other built-in tools come from the organization. It runs only
    when the tools change, so an agent that holds an older key can
    still be renamed or turned off.
    """
    prefix = f'{models.BUILTIN_TOOL_SERVER}.'
    unknown = sorted(
        key
        for key in tools
        if key.startswith(prefix) and key not in models.OPT_IN_BUILTIN_TOOLS
    )
    if unknown:
        raise _unprocessable(
            f'Unknown built-in tool key(s) {unknown!r}: the agent can turn '
            f'on only {sorted(models.OPT_IN_BUILTIN_TOOLS)!r}'
        )


async def _validate_tools(
    db: graph.Pool, org_slug: str, tools: AgentTools
) -> None:
    """Raise 422 for an unknown built-in tool key, or when a tool names
    an environment that is not in the org.

    The other tool keys are not checked, because a tool server can be
    offline when the agent is saved.
    """
    _check_builtin_tools(tools)
    slugs = sorted(
        {
            slug
            for config in tools.values()
            for slug in config.environments or []
        }
    )
    if not slugs:
        return
    records = await db.execute(
        _ENVIRONMENTS_FOUND_QUERY,
        {'org_slug': org_slug, 'slugs': slugs},
        ['env_slug', 'found'],
    )
    missing = [
        graph.parse_agtype(r['env_slug'])
        for r in records
        if not graph.parse_agtype(r['found'])
    ]
    if missing:
        raise _unprocessable(
            f'Environment slug(s) not found: {sorted(missing)!r}'
        )


async def _validate_subagents(
    db: graph.Pool,
    org_slug: str,
    subagents: list[models.AgentSubagent],
) -> None:
    """Raise 422 when a subagent is not in the org.

    An agent can be its own subagent, and cycles are allowed: the
    harness caps the delegation depth at 2, so a child ticket never
    starts another child.
    """
    ids = [item.agent_id for item in subagents]
    found = await _find_subagents(db, org_slug, ids)
    missing = sorted(set(ids) - set(found))
    if missing:
        raise _unprocessable(f'Subagent id(s) not found: {missing!r}')


async def _check_platform(
    store: harness.HarnessStore,
    org_id: str,
    settings: models.AgentSettings,
    current: models.AgentSettings | None,
) -> models.AgentSettings:
    """Check the platform fields of ``settings``; pin its plugins.

    ``current`` is the stored settings of the agent, so a plugin that
    keeps its ``sha`` keeps its pin. A plugin that the organization
    gives every agent gets the default's pin.

    Raises:
        422: A secret reference does not parse, a new GitHub App
            binding is not an enabled ``github_app`` binding of the
            org, the settings widen the organization's agent
            platform configuration, a plugin cannot be pinned or maps
            an MCP header variable that the runner cannot relay, or a
            new egress destination is not one of the org, or is
            global.

    """
    try:
        for reference in settings.secrets:
            platform.check_reference(reference)
        if settings.github_app_binding is not None:
            platform.check_reference(settings.github_app_binding, field=False)
    except ValueError as err:
        raise _unprocessable(str(err)) from err
    binding = settings.github_app_binding
    if binding is not None and binding != (
        current.github_app_binding if current else None
    ):
        try:
            await platform.github_app_config(store, org_id, binding)
        except ValueError as err:
            raise _unprocessable(str(err)) from err
    await _check_egress(store, org_id, settings, current)
    _version, config = await platform.load(store, org_id)
    problems = platform.widenings(config, settings)
    if problems:
        raise _unprocessable(
            'The agent widens the organization agent platform '
            'configuration: ' + '; '.join(problems)
        )
    if not settings.plugins:
        return settings
    found = {row['slug']: row for row in await store.marketplaces(org_id)}
    try:
        plugins = platform.pin_plugins(
            settings.plugins,
            current.plugins if current else [],
            found,
            config.default_plugins,
        )
        for plugin in plugins:
            platform.check_server_secrets(plugin)
    except ValueError as err:
        raise _unprocessable(str(err)) from err
    return settings.model_copy(update={'plugins': plugins})


async def _check_egress(
    store: harness.HarnessStore,
    org_id: str,
    settings: models.AgentSettings,
    current: models.AgentSettings | None,
) -> None:
    """Check the egress destinations that ``settings`` adds.

    A destination that the agent has already keeps passing, so a
    later change to it does not block an unrelated save.

    Raises:
        422: A new destination is not a live destination of the
            organization, or is global (every chain of the
            organization has it).

    """
    added = set(settings.egress_destinations) - set(
        current.egress_destinations if current else []
    )
    if not added:
        return
    rows = {
        row['local_slug']: row
        for row in await store.egress_destinations(org_id)
    }
    problems: list[str] = []
    for slug in sorted(added):
        row = rows.get(slug)
        if row is None:
            problems.append(f'{slug!r} not found')
        elif row['is_global']:
            problems.append(f'{slug!r} is global')
    if problems:
        raise _unprocessable('Egress destinations: ' + '; '.join(problems))


def _is_foreign_prompt(org_slug: str, namespace: str, slug: str) -> bool:
    """Return ``True`` for a prompt that another organization owns.

    A prompt in an org-scoped namespace (``agents/``, ``workflows/``)
    with the slug ``<org>.<name>`` belongs to ``<org>``. A slug with no
    ``.``, or a prompt in another namespace, belongs to no
    organization.
    """
    owner = prompts._prompt_org(namespace, slug)  # pyright: ignore[reportPrivateUsage]
    return owner is not None and owner != org_slug


def _check_prompt_scope(org_slug: str, ref: str | None) -> None:
    """Reject an org-scoped prompt of another organization.

    An org-scoped prompt has the slug ``<org_slug>.<name>``. An
    organization rename moves only the references of its own agents,
    so a reference from another organization would keep the old key
    and stop resolving, and it would read the prompt of another
    organization.

    Raises:
        422: ``ref`` names an org-scoped prompt of another
            organization.

    """
    if ref is None:
        return
    namespace, prompt_slug, _selector = prompt_resolve.parse_ref(ref)
    if _is_foreign_prompt(org_slug, namespace, prompt_slug):
        raise _unprocessable(
            f'prompt_ref {namespace}/{prompt_slug} is not a prompt of the '
            f'{org_slug!r} organization'
        )


async def _label_move(
    db: graph.Pool,
    org_id: str,
    ref: tuple[str, str, str | None],
    version: int,
    principal: str,
) -> tuple[models.Prompt, str, graph_cypher.Statement | None]:
    """Return the prompt, the label, and the statement that moves the
    label of the parsed reference ``ref`` to ``version``.

    The label is the selector of ``ref``, else the default label. The
    statement is ``None`` when the label is already at the version.

    Raises:
        prompt_resolve.PromptNotFound: No such prompt or version.

    """
    namespace, prompt_slug, selector = ref
    prompt, _latest = await prompt_resolve.fetch_prompt(
        db, namespace, prompt_slug, org_id=org_id
    )
    await prompt_resolve.fetch_version(db, prompt, version)
    label = selector or prompt.default_label
    if any(
        item.name == label and item.version == version
        for item in prompt.labels
    ):
        return prompt, label, None
    labels = prompts.moved_labels(prompt, label, version, principal)
    return (
        prompt,
        label,
        prompts.labels_statement(prompt, labels, prompt.default_label),
    )


def _is_version_selector(selector: str | None) -> bool:
    """Whether a reference selector names a version number, not a
    label."""
    return selector is not None and selector.isascii() and selector.isdigit()


async def _save_label_move(
    db: graph.Pool,
    org_id: str,
    org_slug: str,
    snapshot: AgentSnapshot,
    auth: permissions.AuthContext,
    move_label: bool,
) -> graph_cypher.Statement | None:
    """Return the statement that moves the label of ``prompt_ref`` to
    ``prompt_version``, for a save with ``move_prompt_label`` (#1450).

    The agent write runs it in its transaction, so the label moves only
    when the agent is saved. When the label is already at the version,
    the statement writes the same labels: it still fails when another
    request changes the prompt before the agent write commits. Return
    ``None`` when ``move_label`` is false or the reference names a
    version number. The caller needs the permission of the label route
    (see :func:`prompts.can_promote`).

    Raises:
        403: The caller cannot move a label of the prompt.
        409: The prompt is archived.
        422: No ``prompt_ref`` or ``prompt_version``, or no such prompt
            or version in the organization.

    """
    if not move_label:
        return None
    if snapshot.prompt_ref is None or snapshot.prompt_version is None:
        raise _unprocessable(
            'move_prompt_label needs prompt_ref and prompt_version'
        )
    _check_prompt_scope(org_slug, snapshot.prompt_ref)
    ref = prompt_resolve.parse_ref(snapshot.prompt_ref)
    namespace, prompt_slug, selector = ref
    if _is_version_selector(selector):
        return None
    await prompts._require_promote(  # pyright: ignore[reportPrivateUsage]
        db, auth, namespace, prompt_slug, org_slug
    )
    try:
        move = await _label_move(
            db, org_id, ref, snapshot.prompt_version, auth.principal_name
        )
    except prompt_resolve.PromptNotFound as e:
        raise _unprocessable(str(e)) from e
    prompt, _label, statement = move
    if prompt.org_id != org_id:
        # Like the label route: an organization moves only the labels of
        # its own prompts, never of a default prompt.
        raise _unprocessable(
            f'The {org_slug!r} organization has no prompt '
            f'{namespace}/{prompt_slug}'
        )
    prompts._check_not_archived(prompt)  # pyright: ignore[reportPrivateUsage]
    return statement or prompts.labels_statement(
        prompt, prompt.labels, prompt.default_label
    )


def _version_conflict_detail(n: int) -> str:
    return (
        f'Version {n} of this agent was saved by another request; '
        'reload the agent and try again'
    )


def _version_statement(
    agent_id: str,
    n: int,
    snapshot: AgentSnapshot,
    summary: str | None,
    created_by: str,
) -> graph_cypher.Statement:
    """Return the statement that writes version ``n`` of an agent."""
    props: dict[str, typing.Any] = {
        'id': nanoid.generate(),
        'agent_id': agent_id,
        'n': n,
        'summary': summary,
        'snapshot': json.dumps(snapshot.model_dump(mode='json')),
        'created_by': created_by,
        'created_at': _now(),
    }
    query = (
        'MATCH (a:Agent {{id: {agent_id}}})'
        f' CREATE (v:AgentVersion {props_template(props)})'
        ' CREATE (v)-[:VERSION_OF]->(a)'
        ' RETURN v.n AS n'
    )
    return graph_cypher.Statement(query, props)


async def _check_team_move(
    db: graph.Pool,
    auth: permissions.AuthContext,
    org_id: str,
    agent_id: str,
) -> None:
    """Raise 403 unless the caller may move the agent to another team.

    The owner team may delete the agent and grant it secrets, so only
    an admin, a caller with ``agent:delete``, or a member of the
    current owner team moves it.
    """
    if not (
        auth.is_admin
        or 'agent:delete' in auth.permissions
        or await teams.owns_agents(db, auth, org_id, [agent_id])
    ):
        raise autonomous.forbidden(
            'owner_team_forbidden',
            'Only a member of the owner team can change the team',
        )


def _check_memory(
    auth: permissions.AuthContext,
    settings: models.AgentSettings,
    current: models.AgentSettings | None,
) -> None:
    """Raise 403 unless the caller can read and edit the memory that
    the change gives the agent. Without this check a person could get
    an agent to read or edit memory that they cannot.
    """
    new, old = settings.memory, current.memory if current else None
    reads = bool(set(new.read) - set(old.read if old else ()))
    reads |= new.enabled and not (old and old.enabled)
    writes = bool(set(new.write) - set(old.write if old else ()))
    # The agent can read the folders that it can write.
    reads |= writes
    for needed, added in (('memory:read', reads), ('memory:write', writes)):
        if added and not (
            auth.is_admin or permissions.holds(needed, auth.permissions)
        ):
            raise autonomous.forbidden(
                'memory_forbidden',
                f'Giving an agent this memory needs {needed}',
            )


async def _check_owner_team(
    db: graph.Pool, auth: permissions.AuthContext, team_id: str
) -> None:
    """Raise 403 unless the caller is an admin or a member of the team
    that will own the agent. Without this check the caller could make
    an agent that they cannot then delete (see :func:`delete_agent`).
    """
    if not auth.is_admin and not await teams.is_member(db, auth, team_id):
        raise autonomous.forbidden(
            'owner_team_forbidden',
            'Only an admin or a member of the owner team can give an '
            'agent to that team',
        )


async def _check_target(
    db: graph.Pool,
    auth: permissions.AuthContext,
    org_id: str,
    org_slug: str,
    agent_id: str,
    target: AgentSnapshot,
    current: AgentSnapshot,
) -> str | None:
    """Check the fields of ``target`` that differ from ``current``.

    Returns:
        The id of the new owner team, or ``None`` when the team does
        not change.

    """
    team_id: str | None = None
    if target.slug != current.slug:
        await _assert_slug_free(db, org_slug, target.slug)
    if target.prompt_ref != current.prompt_ref:
        _check_prompt_scope(org_slug, target.prompt_ref)
    if target.team != current.team:
        await _check_team_move(db, auth, org_id, agent_id)
        team_id = await _team_id(db, org_id, target.team)
        await _check_owner_team(db, auth, team_id)
    if (target.team, target.prompt_ref, target.prompt_version) != (
        current.team,
        current.prompt_ref,
        current.prompt_version,
    ):
        await _check_model_teams(db, org_id, target, team_id)
    if target.tags != current.tags:
        await org_tags.require_ids(db, org_slug, target.tags)
    if target.tools != current.tools:
        await _validate_tools(db, org_slug, target.tools)
    if target.subagents != current.subagents:
        await _validate_subagents(db, org_slug, target.subagents)
    return team_id


async def _apply(
    db: graph.Pool,
    org_id: str,
    org_slug: str,
    existing: dict[str, typing.Any],
    target: AgentSnapshot,
    enabled: bool,
    summary: str | None,
    auth: permissions.AuthContext,
    label_move: graph_cypher.Statement | None = None,
    anthropic: AnthropicClient | None = None,
) -> dict[str, typing.Any]:
    """Write ``target`` and ``enabled`` over the stored agent.

    A new version is written only when the snapshot changes. All the
    writes, and ``label_move`` when it is given, run in one
    transaction.

    With ``anthropic``, the description of ``target`` is ignored and a
    model writes it after the checks (see :func:`_describe`). Without
    it (a restore), the description of ``target`` is written.
    """
    current = _snapshot_of(existing)
    moves = _label_moves(
        str(existing['id']), existing.get('version'), current, label_move
    )
    if anthropic is not None:
        target = target.model_copy(update={'description': current.description})
    config_changed = target != current
    enabled_changed = enabled != bool(existing.get('enabled', True))
    fill = (
        anthropic is not None
        and anthropic.available
        and not current.description
    )
    if not config_changed and not enabled_changed and not fill:
        if moves:
            await _execute(db, org_id, org_slug, moves, None, target, current)
        return existing

    agent_id = str(existing['id'])
    ids = {'id': agent_id}
    props: dict[str, typing.Any] = {'updated_at': _now()}
    # Write enabled only when this save changes it, so a save that
    # waits on the model does not undo a concurrent enable or disable.
    if enabled_changed:
        props['enabled'] = enabled
    statements: list[graph_cypher.Statement] = list(moves)
    n: int | None = None
    team_id: str | None = None
    if config_changed:
        team_id = await _check_target(
            db, auth, org_id, org_slug, agent_id, target, current
        )
    if anthropic is not None:
        target = target.model_copy(
            update={
                'description': await _describe(
                    db, anthropic, org_id, org_slug, target, current, auth
                )
            }
        )
        config_changed = target != current
    if not config_changed and not enabled_changed:
        if moves:
            await _execute(db, org_id, org_slug, moves, None, target, current)
        return existing
    if config_changed:
        n = int(existing['_latest']) + 1
        # The version is written first. Its unique index stops a
        # concurrent save before that save changes the agent.
        statements.append(
            _version_statement(
                agent_id, n, target, summary, auth.principal_name
            )
        )
        if team_id is not None:
            statements += [
                graph_cypher.Statement(_DETACH_TEAM_QUERY, ids),
                graph_cypher.Statement(
                    _ATTACH_TEAM_QUERY, {**ids, 'team_id': team_id}
                ),
            ]
        if target.tags != current.tags:
            statements += org_tags.replace_statements(
                _AGENT_NODE, ids, org_slug, target.tags
            )
        props.update(
            {
                'name': target.name,
                'slug': target.slug,
                'description': target.description,
                'icon': target.icon,
                'slack_channel': target.slack_channel,
                'prompt_ref': target.prompt_ref,
                'prompt_version': target.prompt_version,
                'settings': _settings_json(target.settings),
                'tools': _tools_json(target.tools),
                'subagents': _subagents_json(target.subagents),
                'version': n,
            }
        )

    statements.append(
        graph_cypher.Statement(
            'MATCH (a:Agent {{id: {agent_id}}})'
            f' {set_clause("a", props)}'
            ' RETURN a.slug AS slug',
            {**props, 'agent_id': agent_id},
        )
    )
    await _execute(db, org_id, org_slug, statements, n, target, current)
    return await _fetch_agent(db, org_slug, target.slug)


#: Matches the agent at the version and the prompt fields that the
#: request read, before a label move in an agent write batch. The prompt
#: fields catch a save in the gap of a create, which also writes
#: version 1. The no-op ``SET`` takes the row lock until the batch
#: commits, so a concurrent delete or save waits for the commit, or this
#: batch fails and rolls the label move back.
_AGENT_REVISION_QUERY: typing.LiteralString = (
    'MATCH (a:Agent {{id: {agent_id}}}) WHERE a.version = {version}'
    " AND COALESCE(a.prompt_ref, '') = {prompt_ref}"
    ' AND COALESCE(a.prompt_version, 0) = {prompt_version}'
    ' SET a.id = a.id RETURN a.id AS id'
)


def _label_moves(
    agent_id: str,
    version: int | None,
    read: AgentSnapshot,
    label_move: graph_cypher.Statement | None,
) -> list[graph_cypher.Statement]:
    """Return the statements of a label move in an agent write batch.

    The label moves only while the agent is at ``version`` with the
    prompt fields of ``read``, as the request read it: a delete or
    another save during the request must not leave the label moved
    (#1450).
    """
    if label_move is None:
        return []
    return [
        graph_cypher.Statement(
            _AGENT_REVISION_QUERY,
            {
                'agent_id': agent_id,
                'version': version,
                'prompt_ref': read.prompt_ref or '',
                'prompt_version': read.prompt_version or 0,
            },
            expect_rows=True,
        ),
        label_move,
    ]


#: The first statement of each agent write batch (:func:`_execute`).
_ORG_SLUG_GUARD_QUERY: typing.LiteralString = (
    'MATCH (o:Organization {{id: {org_id}, slug: {org_slug}}})'
    ' RETURN o.id AS id'
)


async def _execute(
    db: graph.Pool,
    org_id: str,
    org_slug: str,
    statements: list[graph_cypher.Statement],
    n: int | None,
    target: AgentSnapshot,
    current: AgentSnapshot,
) -> None:
    """Run the statements of :func:`_apply` in one transaction.

    The version, the properties, the edges, and a label move are all
    written, or none is. If the agent was deleted, every agent MATCH
    finds nothing, nothing is written, and the next read gives 404.

    The batch holds the shared lock on the organization, which an
    organization rename holds exclusively, and writes only while the
    organization still has ``org_slug``. So a rename cannot commit
    between the checks of this request and its write, and this write
    cannot put back a pre-rename prompt reference.
    """
    guard = graph_cypher.Statement(
        _ORG_SLUG_GUARD_QUERY,
        {'org_id': org_id, 'org_slug': org_slug},
        expect_rows=True,
    )
    try:
        await db._execute_batch(  # pyright: ignore[reportPrivateUsage]
            [guard, *statements],
            shared_lock=relational.organization_delete_lock_key(org_id),
        )
    except graph.StatementMatchedNothing as exc:
        if exc.args and exc.args[0] == _ORG_SLUG_GUARD_QUERY:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'Organization {org_slug!r} was renamed or deleted '
                'while this request ran; reload the agent and try again',
            ) from exc
        if exc.args and exc.args[0] == _AGENT_REVISION_QUERY:
            raise fastapi.HTTPException(
                status_code=409,
                detail='The agent was changed or deleted while this '
                'request ran; reload the agent and try again',
            ) from exc
        # Only the label move expects rows.
        raise fastapi.HTTPException(
            status_code=409, detail=prompts.PROMPT_CHANGED_DETAIL
        ) from exc
    except psycopg.errors.UniqueViolation as exc:
        if n is not None and (
            target.slug == current.slug
            or exc.diag.table_name == 'AgentVersion'
        ):
            detail = _version_conflict_detail(n)
        else:
            detail = _slug_taken_detail(target.slug)
        raise fastapi.HTTPException(status_code=409, detail=detail) from exc


# --- Agent endpoints ---------------------------------------------------


@agents_router.post('/', status_code=201, response_model=AgentResponse)
async def create_agent(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    data: AgentCreate,
    db: graph.Pool,
    store: harness.Store,
    anthropic: InjectAnthropicClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:create')),
    ],
) -> dict[str, typing.Any]:
    """Create an agent in ``org_slug`` and write its version 1. A model
    writes the description (see :func:`_describe`).

    Raises:
        403: ``owner_team_forbidden``: the caller is not an admin or a
            member of the owner team.
        404: No such organization.
        409: The org has an agent with this slug.
        422: The team, a tag, a tool environment, or a subagent is not
            in the org, a subagent is given two times,
            ``prompt_ref`` does not parse or names an ``agents/``
            prompt of another organization, or a platform field is
            not valid (see :func:`_check_platform`).

    """
    snapshot = _snapshot_from(data)
    _check_prompt_scope(org_slug, snapshot.prompt_ref)
    team_id = await _team_id(db, org_id, data.team)
    await _check_owner_team(db, auth, team_id)
    _check_memory(auth, snapshot.settings, None)
    snapshot.settings = await _check_platform(
        store, org_id, snapshot.settings, None
    )
    await _check_model_teams(db, org_id, snapshot, team_id)
    await org_tags.require_ids(db, org_slug, snapshot.tags)
    await _validate_tools(db, org_slug, snapshot.tools)
    await _validate_subagents(db, org_slug, snapshot.subagents)
    await _assert_slug_free(db, org_slug, data.slug)
    label_move = await _save_label_move(
        db, org_id, org_slug, snapshot, auth, data.move_prompt_label
    )
    snapshot.description = await _describe(
        db, anthropic, org_id, org_slug, snapshot, None, auth
    )

    now = _now()
    agent_id = nanoid.generate()
    props: dict[str, typing.Any] = {
        'id': agent_id,
        'name': snapshot.name,
        'slug': snapshot.slug,
        'description': snapshot.description,
        'icon': snapshot.icon,
        'enabled': data.enabled,
        'slack_channel': snapshot.slack_channel,
        'prompt_ref': snapshot.prompt_ref,
        'prompt_version': snapshot.prompt_version,
        'settings': _settings_json(snapshot.settings),
        'tools': _tools_json(snapshot.tools),
        'subagents': _subagents_json(snapshot.subagents),
        'version': 1,
        'created_at': now,
        'updated_at': now,
    }
    # ``org_id`` is copied from the organization so that the
    # ``(org_id, slug)`` unique index stops a concurrent create. The
    # service account is made in the same statement. A duplicate gets
    # its own service account, because it is a new agent.
    query = (
        'MATCH (o:Organization {{slug: {org_slug}}}),'
        ' (t:Team {{id: {team_id}}})'
        f' CREATE (a:Agent {props_template(props)})'
        ' SET a.org_id = o.id'
        ' CREATE (a)-[:BELONGS_TO]->(o)'
        ' CREATE (a)-[:OWNED_BY]->(t)'
        + _CREATE_SERVICE_ACCOUNT
        + ' RETURN a.id AS id'
    )
    records: list[dict[str, typing.Any]] = []
    for attempt in range(2):
        try:
            records = await db.execute(
                query,
                {
                    **props,
                    **await _service_account_params(
                        db.execute, agent_id, snapshot.name
                    ),
                    'org_slug': org_slug,
                    'team_id': team_id,
                },
                ['id'],
            )
            break
        except psycopg.errors.UniqueViolation as exc:
            # A concurrent create in another org can take the service
            # account slug first. The next attempt sees that slug as
            # taken and adds the agent id to it.
            if exc.diag.table_name != 'ServiceAccount':
                raise fastapi.HTTPException(
                    status_code=409,
                    detail=_slug_taken_detail(snapshot.slug),
                ) from exc
            if attempt:
                raise fastapi.HTTPException(
                    status_code=409,
                    detail=(
                        f'Service account slug for {snapshot.name!r} is in use'
                    ),
                ) from exc
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {org_slug!r} not found',
        )
    # The graph has no transaction across these writes. If a write
    # fails, remove the agent, so that no agent exists without its
    # version 1. The label move is in the transaction of version 1, so
    # it moves only when the create completes.
    version: graph_cypher.Statement | None = None
    try:
        if snapshot.tags:
            await org_tags.execute(
                db,
                [
                    org_tags.attach_statement(
                        _AGENT_NODE, {'id': agent_id}, org_slug, snapshot.tags
                    )
                ],
            )
        version = _version_statement(
            agent_id, 1, snapshot, data.version_summary, auth.principal_name
        )
        await _execute(
            db,
            org_id,
            org_slug,
            [version, *_label_moves(agent_id, 1, snapshot, label_move)],
            1,
            snapshot,
            snapshot,
        )
    except Exception:
        written = {
            (_props(row['v']) or {}).get('id')
            for row in await db.execute(
                _VERSIONS_QUERY, {'id': agent_id}, ['v']
            )
        }
        # A lost COMMIT acknowledgement can raise after version 1 and the
        # label move are durable. Then the create succeeded: keep it.
        if version is not None and version.params['id'] in written:
            LOGGER.warning('The create of agent %s committed', agent_id)
            return await _fetch_agent(db, org_slug, snapshot.slug)
        # Another request wrote a version of the agent: it is not ours to
        # delete.
        if written:
            raise
        LOGGER.warning('Removing agent %s after a failed create', agent_id)
        await db.execute(_DELETE_VERSIONS_QUERY, {'id': agent_id}, [])
        await db.execute(_DELETE_AGENT_QUERY, {'id': agent_id}, ['deleted'])
        raise
    return await _fetch_agent(db, org_slug, snapshot.slug)


@agents_router.get('/', response_model=list[AgentResponse])
async def list_agents(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
    subagent: typing.Annotated[
        str | None,
        fastapi.Query(
            min_length=1,
            description='An agent id or slug. Returns only the agents '
            'that list the agent as a subagent.',
        ),
    ] = None,
) -> list[dict[str, typing.Any]]:
    """List the agents in an organization, by name."""
    records, starred = await asyncio.gather(
        db.execute(_LIST_QUERY, {'org_slug': org_slug}, _COLUMNS),
        db.execute(
            _STARRED_QUERY,
            {'org_slug': org_slug, 'principal': auth.principal_name},
            ['id'],
        ),
    )
    starred_ids = {str(graph.parse_agtype(r['id'])) for r in starred}
    agents = [_parse_row(record) for record in records]
    for agent in agents:
        agent['starred'] = str(agent['id']) in starred_ids
    # The org's agents are all here, so no other query is necessary.
    targets = {str(a['id']): a for a in agents}
    if subagent is not None:
        agents = _delegators_of(agents, subagent)
    for agent in agents:
        _resolve_subagents(agent, targets)
    agents.sort(key=lambda a: str(a.get('name', '')).lower())
    return agents


@agents_router.put('/{slug}/star', status_code=204)
async def star_agent(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
) -> None:
    """Star the agent as the calling principal. Idempotent."""
    records = await db.execute(
        _STAR_QUERY,
        {
            'org_slug': org_slug,
            'slug': slug,
            'principal': auth.principal_name,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        ['id'],
    )
    if not records:
        # Also when the caller is a service account: it has no
        # ``User`` vertex to hold the star.
        raise _not_found(slug)


@agents_router.delete('/{slug}/star', status_code=204)
async def unstar_agent(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
) -> None:
    """Remove the caller's star. Idempotent."""
    await db.execute(
        _UNSTAR_QUERY,
        {'org_slug': org_slug, 'slug': slug, 'principal': auth.principal_name},
    )


@agents_router.get(
    '/tool-catalog', response_model=agent_tools.AgentToolCatalog
)
async def get_agent_tool_catalog(
    org_slug: str,
    request: fastapi.Request,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
    refresh: bool = False,
) -> agent_tools.AgentToolCatalog:
    """List the Imbi tools that an agent can use.

    When the tools cannot be made, the catalog has an error code in
    ``error`` and no tools. The
    error text goes only to the log. The catalog is kept for five
    minutes; ``refresh=true`` lists it again and needs
    ``agent:write``. The catalog is the same in each organization.

    Raises:
        403: ``refresh=true`` and the caller does not have
            ``agent:write``.

    """
    _ = org_slug
    if refresh and not (auth.is_admin or 'agent:write' in auth.permissions):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Permission denied: refresh needs agent:write',
        )
    return await agent_tools.get_catalog(
        valkey_client, request.app.openapi, refresh=refresh
    )


@agents_router.get('/{slug}', response_model=AgentResponse)
async def get_agent(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
) -> dict[str, typing.Any]:
    """Get an agent by slug."""
    return await _fetch_agent(db, org_slug, slug)


@agents_router.put('/{slug}', response_model=AgentResponse)
async def update_agent(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    slug: str,
    data: AgentUpdate,
    db: graph.Pool,
    store: harness.Store,
    anthropic: InjectAnthropicClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:write')),
    ],
) -> dict[str, typing.Any]:
    """Update an agent (whole-or-partial replace).

    Fields that are not in the body keep their values. A model writes
    the description (see :func:`_describe`).
    """
    existing = await _fetch_agent(db, org_slug, slug)
    document = _current_document(existing)
    document.update(data.model_dump(exclude_unset=True))
    try:
        merged = AgentWrite.model_validate(document)
    except pydantic.ValidationError as e:
        raise _unprocessable(f'Validation error: {e.errors()}') from e
    target = _snapshot_from(merged)
    current = _snapshot_of(existing).settings
    _check_memory(auth, target.settings, current)
    target.settings = await _check_platform(
        store, org_id, target.settings, current
    )
    return await _apply(
        db,
        org_id,
        org_slug,
        existing,
        target,
        merged.enabled,
        merged.version_summary,
        auth,
        await _save_label_move(
            db, org_id, org_slug, target, auth, merged.move_prompt_label
        ),
        anthropic=anthropic,
    )


@agents_router.patch('/{slug}', response_model=AgentResponse)
async def patch_agent(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    store: harness.Store,
    anthropic: InjectAnthropicClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:write')),
    ],
) -> dict[str, typing.Any]:
    """Partially update an agent with JSON Patch (RFC 6902).

    ``/team`` is a team slug and ``/tags`` a list of tag slugs. Add
    ``/version_summary`` to put a note on the version. A model writes
    the description (see :func:`_describe`); a ``/description``
    operation is ignored.
    """
    existing = await _fetch_agent(db, org_slug, slug)
    patched = json_patch.apply_patch(
        _current_document(existing), operations, _READONLY_PATHS
    )
    # apply_patch does not know the types, so validate again.
    try:
        merged = AgentWrite.model_validate(patched)
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400, detail=f'Validation error: {e.errors()}'
        ) from e
    target = _snapshot_from(merged)
    current = _snapshot_of(existing).settings
    _check_memory(auth, target.settings, current)
    target.settings = await _check_platform(
        store, org_id, target.settings, current
    )
    return await _apply(
        db,
        org_id,
        org_slug,
        existing,
        target,
        merged.enabled,
        merged.version_summary,
        auth,
        await _save_label_move(
            db, org_id, org_slug, target, auth, merged.move_prompt_label
        ),
        anthropic=anthropic,
    )


@agents_router.delete('/{slug}', status_code=204)
async def delete_agent(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    secrets: secret_broker.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_any_permission('agent:write', 'agent:delete')
        ),
    ],
) -> None:
    """Delete an agent, every version of it, its documents, and its
    service account, and remove it from the secret grants.

    ``agent:delete`` deletes any agent. With only ``agent:write``, the
    caller must be a member of the owner team of the agent.

    Raises:
        403: The caller has no ``agent:delete`` and is not a member of
            the owner team.
        404: No such agent.
        409: Other agents delegate to this agent, or workflows use it.

    """
    records = await db.execute(
        _SLUG_TAKEN_QUERY, {'slug': slug, 'org_slug': org_slug}, ['id']
    )
    if not records:
        raise _not_found(slug)
    params = {'id': str(graph.parse_agtype(records[0]['id']))}
    if not (
        auth.is_admin
        or 'agent:delete' in auth.permissions
        or await teams.owns_agents(db, auth, org_id, [params['id']])
    ):
        raise autonomous.forbidden(
            'owner_team_forbidden',
            'Only a member of the owner team can delete this agent',
        )
    await _assert_not_delegated_to(db, org_slug, slug, params['id'])
    # ponytail: a save between this check and the delete can still add
    # a reference; the step then fails with agent_not_found.
    used = await store.agent_references(org_id, params['id'])
    if used:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Agent {slug!r} is used in {used} workflow'
            f'{"" if used == 1 else "s"}. Remove it from them first.',
        )
    # One transaction: the documents, the versions, and the agent go
    # together, or none goes.
    await documents.delete_attached(
        db,
        'MATCH (target:Agent {{id: {id}}})',
        params,
        _DELETE_AGENT_QUERY,
        ['deleted'],
        documents.attachment_lock_key('agent', params['id']),
        before=(_DELETE_VERSIONS_QUERY,),
    )
    # After the graph delete: if this fails, a grant keeps an id that
    # no agent has, which matches nothing.
    await secrets.remove_agent(org_id, params['id'], auth.principal_name)


async def _assert_not_delegated_to(
    db: graph.Pool, org_slug: str, slug: str, agent_id: str
) -> None:
    """Raise 409 when other agents in the org delegate to the agent.

    The subagents are stored as JSON, so the match is done here and not
    in the graph.
    """
    records = await db.execute(
        _DELEGATORS_QUERY,
        {'org_slug': org_slug, 'id': agent_id},
        ['name', 'slug', 'subagents'],
    )
    delegators = sorted(
        (
            str(graph.parse_agtype(r['name'])),
            str(graph.parse_agtype(r['slug'])),
        )
        for r in records
        if any(
            item.agent_id == agent_id
            for item in stored_subagents(graph.parse_agtype(r['subagents']))
        )
    )
    if delegators:
        names = ', '.join(f'{name} ({s})' for name, s in delegators)
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Agent {slug!r} is a subagent of: {names}. Remove it '
                'from these agents first.'
            ),
        )


# --- Version endpoints -------------------------------------------------


def _version_response(props: dict[str, typing.Any]) -> AgentVersionResponse:
    snapshot: typing.Any = props.get('snapshot') or {}
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    return AgentVersionResponse(
        n=int(props['n']),
        summary=props.get('summary'),
        snapshot=AgentSnapshot.model_validate(snapshot),
        created_by=str(props.get('created_by', '')),
        created_at=props['created_at'],
    )


async def _fetch_version(
    db: graph.Pool, agent_id: str, n: int
) -> AgentVersionResponse:
    """Read version ``n`` of an agent, or raise 404."""
    records = await db.execute(_VERSION_QUERY, {'id': agent_id, 'n': n}, ['v'])
    props = _props(records[0]['v']) if records else None
    if props is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Version {n} not found'
        )
    return _version_response(props)


@agents_router.get(
    '/{slug}/versions', response_model=list[AgentVersionResponse]
)
async def list_agent_versions(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
) -> list[AgentVersionResponse]:
    """List every version of an agent, newest first."""
    agent = await _fetch_agent(db, org_slug, slug)
    records = await db.execute(_VERSIONS_QUERY, {'id': agent['id']}, ['v'])
    versions = [
        _version_response(props)
        for record in records
        if (props := _props(record['v'])) is not None
    ]
    versions.sort(key=lambda v: v.n, reverse=True)
    return versions


@agents_router.get('/{slug}/versions/{n}', response_model=AgentVersionResponse)
async def get_agent_version(
    org_slug: str,
    slug: str,
    n: int,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:read')),
    ],
) -> AgentVersionResponse:
    """Get one version of an agent."""
    agent = await _fetch_agent(db, org_slug, slug)
    return await _fetch_version(db, str(agent['id']), n)


@agents_router.post(
    '/{slug}/versions/{n}/restore', response_model=AgentResponse
)
async def restore_agent_version(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    slug: str,
    n: int,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('agent:write')),
    ],
) -> dict[str, typing.Any]:
    """Apply the snapshot of version ``n`` and write a new version.

    The new version has the summary ``Restored v{n}``. When the
    snapshot is the same as the configuration now, no version is
    written. ``enabled`` does not change. A subagent in the snapshot
    that no longer exists is dropped, and the summary tells so.

    When the snapshot has ``prompt_ref`` and ``prompt_version``, the
    label that the reference names (the default label when it names
    none) moves to that prompt version in the same transaction. The
    ``agent:write`` that this route needs is enough for that (see
    :func:`prompts.can_promote`). A reference that names a version
    number moves no label. A label
    moves only on the agent's own prompt: a prompt in the ``agents``
    namespace that the ``prompt_ref`` of the agent names now, with a
    slug that starts with ``<org_slug>.``.

    Raises:
        404: No such agent or version.
        409: The snapshot slug is taken by another agent, the label
            must move on a prompt that is not the agent's own
            ``agents/<org_slug>.`` prompt, the prompt or its version no
            longer exists, or the prompt changed while this request
            ran.
        422: The snapshot team or a snapshot tag no longer exists.

    """
    existing = await _fetch_agent(db, org_slug, slug)
    version = await _fetch_version(db, str(existing['id']), n)
    snapshot = version.snapshot
    found = await _find_subagents(
        db, org_slug, [s.agent_id for s in snapshot.subagents]
    )
    kept = [s for s in snapshot.subagents if s.agent_id in found]
    summary = f'Restored v{n}'
    dropped = len(snapshot.subagents) - len(kept)
    if dropped:
        snapshot = snapshot.model_copy(update={'subagents': kept})
        noun = 'subagent' if dropped == 1 else 'subagents'
        summary += f'; dropped {dropped} missing {noun}'
    _check_memory(auth, snapshot.settings, _snapshot_of(existing).settings)
    label_move = await _restore_label_move(
        db, org_id, org_slug, snapshot, existing.get('prompt_ref'), auth
    )
    return await _apply(
        db,
        org_id,
        org_slug,
        existing,
        snapshot,
        bool(existing.get('enabled', True)),
        summary,
        auth,
        label_move,
    )


async def _restore_label_move(
    db: graph.Pool,
    org_id: str,
    org_slug: str,
    snapshot: AgentSnapshot,
    current_ref: str | None,
    auth: permissions.AuthContext,
) -> graph_cypher.Statement | None:
    """Return the statement that moves the prompt label of a restore.

    Return ``None`` when no label must move.

    A restore moves a label only on a prompt in the ``agents``
    namespace that the agent uses now, and only when the prompt slug
    starts with ``<org_slug>.``. Any caller with ``agent:write`` can
    write any ``prompt_ref`` into a version. Without these checks, a
    later restore by a caller with ``agent:write`` could move the
    label of a prompt that other consumers use, or that an agent in
    another organization uses. When the label is already at the
    version, nothing moves and the checks do not apply.

    Raises:
        409: The label must move on a prompt that is not the agent's
            own org-scoped prompt, or the prompt or the prompt version
            no longer exists.

    """
    if snapshot.prompt_ref is None or snapshot.prompt_version is None:
        return None
    ref = prompt_resolve.parse_ref(snapshot.prompt_ref)
    namespace, prompt_slug, selector = ref
    if _is_version_selector(selector):
        return None
    # Reject the prompt of another organization before the fetch, so
    # the response does not tell if that prompt exists (issue #414).
    if _is_foreign_prompt(org_slug, namespace, prompt_slug):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Restoring this version moves a label of {namespace}/'
                f'{prompt_slug}, which is not a prompt of the {org_slug!r} '
                'organization. Move the label in the prompt CMS instead.'
            ),
        )
    try:
        move = await _label_move(
            db, org_id, ref, snapshot.prompt_version, auth.principal_name
        )
    except prompt_resolve.PromptNotFound as e:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Cannot restore the prompt: {e}',
        ) from e
    _prompt, label, statement = move
    if statement is None:
        return None
    current = (
        prompt_resolve.parse_ref(current_ref)[:2] if current_ref else None
    )
    if namespace != AGENT_PROMPT_NAMESPACE or current != (
        namespace,
        prompt_slug,
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Restoring this version moves the {label!r} label of '
                f'{namespace}/{prompt_slug}, which is not the '
                f'{AGENT_PROMPT_NAMESPACE}/ prompt that this agent uses '
                'now. Move the label in the prompt CMS instead.'
            ),
        )
    if not prompt_slug.startswith(f'{org_slug}.'):
        if '.' not in prompt_slug:
            detail = (
                f'Restoring this version moves the {label!r} label of '
                f'{namespace}/{prompt_slug}, which is not scoped to this '
                'organization. Change and save the system prompt of the '
                f'agent once, so that it moves to {namespace}/'
                f'{org_slug}.{prompt_slug}. Then restore this version.'
            )
        else:
            detail = (
                f'Restoring this version moves the {label!r} label of '
                f'{namespace}/{prompt_slug}, which is not a prompt of the '
                f'{org_slug!r} organization. Move the label in the '
                'prompt CMS instead.'
            )
        raise fastapi.HTTPException(status_code=409, detail=detail)
    return statement
