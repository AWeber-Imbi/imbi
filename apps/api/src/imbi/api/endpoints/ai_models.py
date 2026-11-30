"""CRUD for the AI model catalog of an organization.

An :class:`imbi.common.models.AIModel` names one model Imbi may call
and the :class:`~imbi.common.models.AIProvider` that serves it. The
catalog is per organization, like the providers, and is served under
``/organizations/{org_slug}/ai-models``. A model or provider of another
organization is not found (404), and only teams of the organization
can be allowed. ``slug`` is a stable alias so agent configuration can
say ``default-chat``; ``model_id`` is what actually goes on the wire.

``slug`` is unique in the organization by a graph index; the endpoint
also checks it first for a clear 409 message. ``model_id`` is unique
within its provider, which only the endpoint enforces.
"""

import datetime
import decimal
import logging
import typing

import fastapi
import pydantic
import slugify

from imbi.api import teams as org_teams
from imbi.api import workflows
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import ai_providers
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.graph_sql import props_template, set_clause
from imbi.common import graph, models
from imbi.common import patch as json_patch
from imbi.common.llm import discovery, drivers, prices
from imbi.common.llm import resolve as llm_resolve

LOGGER = logging.getLogger(__name__)

ai_models_router = fastapi.APIRouter(
    tags=['AI Models'],
    dependencies=[fastapi.Depends(organizations.member_org_id)],
)

#: Shares the ``ai-providers`` prefix with ``ai_providers_router``: the
#: route is addressed by provider, but its whole job is creating models.
ai_provider_imports_router = fastapi.APIRouter(
    tags=['AI Models'],
    dependencies=[fastapi.Depends(organizations.member_org_id)],
)

OrgId = organizations.MemberOrgId

#: Model fields an admin may set through create / patch. ``provider_id``
#: and ``allowed_team_ids`` are edges rather than properties and are
#: handled separately.
_PATCHABLE_FIELDS: tuple[str, ...] = (
    'name',
    'slug',
    'description',
    'icon',
    'model_id',
    'model_type',
    'kind',
    'enabled',
    'access_scope',
    'context_window',
    'max_output_tokens',
    'input_cost_per_million',
    'output_cost_per_million',
    'cache_read_cost_per_million',
    'cache_write_cost_per_million',
    'cache_write_1h_cost_per_million',
    'default_temperature',
    'default_top_p',
    'monthly_spend_cap',
    'supports_structured_output',
    'supports_forced_tool_choice',
)

#: Paths a patch may not target. ``provider_id`` and
#: ``allowed_team_ids`` are the writable spellings of the two edges;
#: the response's own ``provider``/``provider_name``/``allowed_teams``
#: are derived, and patching one would be dropped silently and answered
#: 200, which reads as "applied".
_READONLY_PATHS: frozenset[str] = json_patch.READONLY_PATHS | frozenset(
    ['/allowed_teams', '/provider', '/provider_name']
)

ModelKind = typing.Literal['chat', 'completion']
ModelType = typing.Literal['generative', 'decision']
AccessScope = typing.Literal['organization', 'restricted']

#: Validates the patched ``allowed_team_ids`` back into a typed list —
#: a JSON Patch body can put anything at that path.
_TEAM_IDS: pydantic.TypeAdapter[list[str]] = pydantic.TypeAdapter(list[str])


class TeamRef(pydantic.BaseModel):
    """A team an access-restricted model is available to."""

    id: str
    name: str
    slug: str


class AIModelCreate(pydantic.BaseModel):
    """Request body for adding a model to the catalog."""

    model_config = pydantic.ConfigDict(protected_namespaces=())

    provider_id: str
    name: str
    model_id: str
    slug: str | None = None
    description: str | None = None
    icon: str | None = None
    #: ``None`` takes the provider driver's default model type.
    model_type: ModelType | None = None
    kind: ModelKind = 'chat'
    enabled: bool = True
    access_scope: AccessScope = 'organization'
    allowed_team_ids: list[str] = pydantic.Field(default_factory=list)
    context_window: int | None = pydantic.Field(default=None, gt=0)
    max_output_tokens: int | None = pydantic.Field(default=None, gt=0)
    input_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    output_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    cache_read_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    cache_write_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    cache_write_1h_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    default_temperature: float | None = pydantic.Field(
        default=None, ge=0, le=2
    )
    default_top_p: float | None = pydantic.Field(default=None, ge=0, le=1)
    monthly_spend_cap: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    supports_structured_output: bool = False
    supports_forced_tool_choice: bool = True


class AIModelResponse(pydantic.BaseModel):
    """A configured model, with its provider and access list resolved."""

    model_config = pydantic.ConfigDict(protected_namespaces=())

    id: str
    name: str
    slug: str
    description: str | None = None
    icon: str | None = None
    provider_id: str
    provider_name: str
    model_id: str
    model_type: ModelType = 'generative'
    kind: ModelKind = 'chat'
    enabled: bool = True
    access_scope: AccessScope = 'organization'
    allowed_teams: list[TeamRef] = pydantic.Field(default_factory=list)
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_cost_per_million: decimal.Decimal | None = None
    output_cost_per_million: decimal.Decimal | None = None
    cache_read_cost_per_million: decimal.Decimal | None = None
    cache_write_cost_per_million: decimal.Decimal | None = None
    cache_write_1h_cost_per_million: decimal.Decimal | None = None
    default_temperature: float | None = None
    default_top_p: float | None = None
    monthly_spend_cap: decimal.Decimal | None = None
    #: USD spent this calendar month (UTC) by prompt runs and agent
    #: tasks. Only the list sets it.
    month_to_date_spend: decimal.Decimal | None = None
    supports_structured_output: bool = False
    supports_forced_tool_choice: bool = True
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


class ImportModelRequest(pydantic.BaseModel):
    """One model selected from a discovery result."""

    model_config = pydantic.ConfigDict(protected_namespaces=())

    model_id: str
    display_name: str | None = None
    context_window: int | None = pydantic.Field(default=None, gt=0)
    max_output_tokens: int | None = pydantic.Field(default=None, gt=0)


class ImportModelsRequest(pydantic.BaseModel):
    """Request body for importing discovered models."""

    models: list[ImportModelRequest] = pydantic.Field(min_length=1)


class ImportResult(pydantic.BaseModel):
    """Outcome of an import: what was created, and what already existed."""

    created: list[AIModelResponse]
    skipped: list[str]


_LIST_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
MATCH (m)-[:SERVED_BY]->(p:AIProvider)
OPTIONAL MATCH (m)-[:ALLOWED_FOR]->(t:Team)
RETURN m, p, o, t
"""

_GET_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
MATCH (m)-[:SERVED_BY]->(p:AIProvider)
OPTIONAL MATCH (m)-[:ALLOWED_FOR]->(t:Team)
RETURN m, p, o, t
"""

_SLUG_TAKEN_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN m.id AS id
"""

_MODEL_ID_TAKEN_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{model_id: {model_id}}})
      -[:SERVED_BY]->(:AIProvider {{id: {provider_id}}})
RETURN m.id AS id
"""

_CLEAR_TEAMS_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})-[r:ALLOWED_FOR]->(:Team)
DELETE r
"""

_ADD_TEAM_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})
MATCH (t:Team {{id: {team_id}}})
MERGE (m)-[:ALLOWED_FOR]->(t)
RETURN t.id AS id
"""

_LINK_PROVIDER_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})
MATCH (p:AIProvider {{id: {provider_id}}})
MERGE (m)-[:SERVED_BY]->(p)
RETURN p.id AS id
"""

#: Runs after ``_LINK_PROVIDER_QUERY`` and keeps the edge to the new
#: provider. Each ``execute`` autocommits, so linking first means a
#: failure between the two writes leaves the model with two provider
#: edges (repairable by another PATCH) rather than none (invisible to
#: ``_LIST_QUERY`` and ``_GET_QUERY``).
_UNLINK_OTHER_PROVIDERS_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})-[r:SERVED_BY]->(p:AIProvider)
WHERE p.id <> {provider_id}
DELETE r
"""


_SLUG_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{id: {id}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN m.slug AS slug
"""

#: The organizations and teams whose default model is the model.
_DEFAULT_OF_QUERY: typing.LiteralString = """
MATCH (s)-[:USES_DEFAULT_MODEL]->(:AIModel {{id: {id}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN s.slug AS slug
"""


def _to_response(
    node: models.AIModel,
    provider_id: str,
    provider_name: str,
    teams: list[TeamRef],
) -> AIModelResponse:
    """Build the wire shape for one model."""
    return AIModelResponse(
        id=node.id,
        name=node.name,
        slug=node.slug,
        description=node.description,
        icon=None if node.icon is None else str(node.icon),
        provider_id=provider_id,
        provider_name=provider_name,
        model_id=node.model_id,
        model_type=node.model_type,
        kind=node.kind,
        enabled=node.enabled,
        access_scope=node.access_scope,
        allowed_teams=sorted(teams, key=lambda t: t.name.lower()),
        context_window=node.context_window,
        max_output_tokens=node.max_output_tokens,
        input_cost_per_million=node.input_cost_per_million,
        output_cost_per_million=node.output_cost_per_million,
        cache_read_cost_per_million=node.cache_read_cost_per_million,
        cache_write_cost_per_million=node.cache_write_cost_per_million,
        cache_write_1h_cost_per_million=(node.cache_write_1h_cost_per_million),
        default_temperature=node.default_temperature,
        default_top_p=node.default_top_p,
        monthly_spend_cap=node.monthly_spend_cap,
        supports_structured_output=node.supports_structured_output,
        supports_forced_tool_choice=node.supports_forced_tool_choice,
        created_at=node.created_at,
        updated_at=node.updated_at,
    )


def parse_model(
    props: dict[str, typing.Any],
    provider_props: dict[str, typing.Any],
    org_props: dict[str, typing.Any],
) -> models.AIModel:
    """Build an ``AIModel`` from the properties of one graph row.

    The provider and organization edges are relationships, not
    properties, so they are reconstructed from the vertices the row was
    matched through. The provider is in the organization of the model.
    """
    return models.AIModel.model_validate(
        {
            **props,
            'organization': org_props,
            'provider': {**provider_props, 'organization': org_props},
        }
    )


def _props(raw: typing.Any) -> dict[str, typing.Any] | None:
    """Return an agtype vertex's properties, or ``None`` for a null."""
    parsed: typing.Any = graph.parse_agtype(raw)
    if not isinstance(parsed, dict):
        return None
    return typing.cast('dict[str, typing.Any]', parsed)


def _team_ref(raw: typing.Any) -> TeamRef | None:
    """Build a :class:`TeamRef` from an agtype vertex, if there is one.

    The team comes from an ``OPTIONAL MATCH``, so a null is expected
    whenever the model is available to everyone.
    """
    props = _props(raw)
    if props is None or not props.get('id'):
        return None
    return TeamRef(
        id=str(props['id']),
        name=str(props.get('name', '')),
        slug=str(props.get('slug', '')),
    )


def _rows_to_responses(
    records: list[dict[str, typing.Any]],
) -> list[AIModelResponse]:
    """Fold ``(m, p, o, t)`` rows into one response per model.

    The team edge is an ``OPTIONAL MATCH``, so a model allowed for three
    teams arrives as three rows, and one allowed for none arrives as a
    single row whose ``t`` is null.
    """
    order: list[str] = []
    nodes: dict[str, models.AIModel] = {}
    providers: dict[str, tuple[str, str]] = {}
    teams: dict[str, dict[str, TeamRef]] = {}
    for record in records:
        props = _props(record.get('m'))
        provider_props = _props(record.get('p'))
        if props is None or provider_props is None:
            continue
        node = parse_model(
            props, provider_props, graph.parse_agtype(record['o'])
        )
        if node.id not in nodes:
            order.append(node.id)
            nodes[node.id] = node
            teams[node.id] = {}
            providers[node.id] = (
                str(provider_props.get('id', '')),
                str(provider_props.get('name', '')),
            )
        team = _team_ref(record.get('t'))
        if team is not None:
            teams[node.id][team.id] = team
    return [
        _to_response(
            nodes[key],
            providers[key][0],
            providers[key][1],
            list(teams[key].values()),
        )
        for key in order
    ]


async def _resolve_teams(
    db: graph.Graph, org_id: str, team_ids: list[str]
) -> list[TeamRef]:
    """Resolve team ids to references, rejecting any that do not exist
    in the organization.

    Raises:
        fastapi.HTTPException: 422 when a team is unknown.

    """
    ids = list(dict.fromkeys(team_ids))
    found = await org_teams.by_id(db, org_id, ids)
    for team_id in ids:
        if team_id not in found:
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'Team {team_id!r} does not exist',
            )
    return [TeamRef(**found[team_id]) for team_id in ids]


def _validate_access(access_scope: str, teams: list[TeamRef]) -> None:
    """Reject a restricted model with nobody allowed to use it."""
    if access_scope == 'restricted' and not teams:
        raise fastapi.HTTPException(
            status_code=422,
            detail=(
                "access_scope 'restricted' requires at least one allowed team"
            ),
        )


def _teams_for_scope(access_scope: str, teams: list[TeamRef]) -> list[TeamRef]:
    """Return the teams that may actually hold an ``ALLOWED_FOR`` edge.

    The server's invariant is that edges exist if and only if the model
    is ``restricted``, so a model with ``access_scope`` ``organization``
    (available to everyone) is stored with
    no edges however many team ids the request supplied. Enforcing it
    here rather than trusting the caller keeps "who may use this model"
    answerable from ``access_scope`` alone, and makes patching the scope
    on its own do the obvious thing to the edges.
    """
    return teams if access_scope == 'restricted' else []


async def _replace_team_edges(
    db: graph.Graph,
    model_id: str,
    teams: list[TeamRef],
    clear_existing: bool = True,
) -> None:
    """Replace a model's ``ALLOWED_FOR`` edges with exactly ``teams``.

    Iterated in app code rather than driven by ``UNWIND``: Apache AGE
    has no ``FOR EACH`` and the lists here are a handful of teams.
    ``clear_existing`` is false for a node created moments ago, which
    cannot have edges yet.
    """
    if clear_existing:
        await db.execute(_CLEAR_TEAMS_QUERY, {'id': model_id}, [])
    for team in teams:
        await db.execute(
            _ADD_TEAM_QUERY, {'id': model_id, 'team_id': team.id}, ['id']
        )


async def _assert_slug_free(
    db: graph.Graph, org_id: str, slug: str, exclude_id: str | None = None
) -> None:
    """Raise 409 when another model of the org has ``slug``."""
    records = await db.execute(
        _SLUG_TAKEN_QUERY, {'slug': slug, 'org_id': org_id}, ['id']
    )
    for record in records:
        found = graph.parse_agtype(record['id'])
        if found and str(found) != exclude_id:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'AI model with slug {slug!r} already exists',
            )


async def _assert_model_id_free(
    db: graph.Graph,
    provider_id: str,
    model_id: str,
    exclude_id: str | None = None,
) -> None:
    """Raise 409 when ``model_id`` is already served by the provider."""
    records = await db.execute(
        _MODEL_ID_TAKEN_QUERY,
        {'model_id': model_id, 'provider_id': provider_id},
        ['id'],
    )
    for record in records:
        found = graph.parse_agtype(record['id'])
        if found and str(found) != exclude_id:
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'AI model with model_id {model_id!r} already exists '
                    f'on this provider'
                ),
            )


def _build(
    payload: dict[str, typing.Any], provider: models.AIProvider
) -> models.AIModel:
    """Validate model properties into a node or raise 422.

    A missing ``model_type`` takes the driver's first model type, so a
    TypeSafe model is a decision model without the caller saying so.
    """
    driver = drivers.get_driver(provider.driver)
    supported = driver.model_types if driver else ('generative',)
    if payload.get('model_type') is None:
        payload = {**payload, 'model_type': supported[0]}
    try:
        node = models.AIModel(
            provider=provider,
            organization=provider.organization,
            org_id=provider.organization.id,
            **payload,
        )
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Validation error: {e.errors()}',
        ) from e
    if node.model_type not in supported:
        raise fastapi.HTTPException(
            status_code=422,
            detail=(
                f'Driver {provider.driver!r} serves only '
                f'{" and ".join(supported)} models, not '
                f'{node.model_type!r}'
            ),
        )
    if node.model_type == 'decision' and (
        node.default_temperature is not None or node.default_top_p is not None
    ):
        raise fastapi.HTTPException(
            status_code=422,
            detail=(
                'default_temperature and default_top_p apply only to '
                'generative models'
            ),
        )
    return node


async def _insert(
    db: graph.Graph,
    node: models.AIModel,
    provider: models.AIProvider,
    teams: list[TeamRef],
) -> AIModelResponse:
    """Persist a new model, its edges, and return the wire shape."""
    now = datetime.datetime.now(datetime.UTC)
    node.created_at = now
    node.updated_at = now
    props = node.model_dump(
        mode='json', exclude={'provider', 'allowed_teams', 'organization'}
    )
    query = (
        f'MATCH (p:AIProvider {{{{id: {{provider_id}}}}}})'
        f'-[:BELONGS_TO]->(o:Organization)'
        f' CREATE (m:AIModel {props_template(props)})'
        f' CREATE (m)-[:SERVED_BY]->(p)'
        f' CREATE (m)-[:BELONGS_TO]->(o)'
        f' RETURN m'
    )
    with conflict_on_unique_violation(
        f'AI model with slug {node.slug!r} already exists'
    ):
        records = await db.execute(
            query, {**props, 'provider_id': provider.id}, ['m']
        )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI provider with id {provider.id!r} not found',
        )
    # A node created moments ago has no edges to clear, and a model
    # available to everyone has none to write, so skip the round trip
    # entirely in the common case.
    if teams:
        await _replace_team_edges(db, node.id, teams, clear_existing=False)
    stored = _props(records[0]['m'])
    if stored is None:
        raise fastapi.HTTPException(
            status_code=500, detail='AI model create returned no properties'
        )
    # Re-parse through the provider node already in hand rather than a
    # handful of its fields: ``AIProvider`` validates across fields (an
    # ``openai_compatible`` provider must carry a ``base_url``), so a
    # partial dict fails validation and 500s the create.
    return _to_response(
        parse_model(
            stored,
            provider.model_dump(mode='json'),
            provider.organization.model_dump(mode='json'),
        ),
        provider.id,
        provider.name,
        teams,
    )


@ai_models_router.get('/', response_model=list[AIModelResponse])
async def list_ai_models(
    org_id: OrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:read')),
    ],
) -> list[AIModelResponse]:
    """List the model catalog of the organization, ordered by name.

    Returns:
        Every configured model with its provider, allowed teams, and
        month-to-date spend.

    """
    _ = auth
    records = await db.execute(
        _LIST_QUERY, {'org_id': org_id}, ['m', 'p', 'o', 't']
    )
    responses = _rows_to_responses(records)
    async with db.pool.connection() as conn:
        spend = await llm_resolve.month_spend(conn, [r.id for r in responses])
    for response in responses:
        response.month_to_date_spend = spend.get(
            response.id, decimal.Decimal(0)
        )
    return sorted(responses, key=lambda r: r.name.lower())


@ai_models_router.post('/', response_model=AIModelResponse, status_code=201)
async def create_ai_model(
    org_id: OrgId,
    data: AIModelCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:create')),
    ],
) -> AIModelResponse:
    """Add a model to the catalog.

    ``allowed_team_ids`` is still validated when ``access_scope`` is
    ``organization``, but no ``ALLOWED_FOR`` edge is written: the model
    is available to everyone and the response reports an empty
    ``allowed_teams``.

    Parameters:
        data: Model configuration.

    Returns:
        The created model.

    Raises:
        404: The provider does not exist in the organization.
        409: The slug is taken, or the provider already serves this
            ``model_id``.
        422: A team does not exist in the organization, or
            ``restricted`` was requested with no teams.

    """
    _ = auth
    provider = await ai_providers.fetch_provider(db, org_id, data.provider_id)
    teams = await _resolve_teams(db, org_id, data.allowed_team_ids)
    _validate_access(data.access_scope, teams)
    teams = _teams_for_scope(data.access_scope, teams)

    payload = data.model_dump(
        exclude={'provider_id', 'allowed_team_ids', 'slug'}
    )
    payload['slug'] = data.slug or slugify.slugify(data.name)
    node = _build(payload, provider)

    await _assert_slug_free(db, org_id, node.slug)
    await _assert_model_id_free(db, provider.id, node.model_id)
    return await _insert(db, node, provider, teams)


@ai_models_router.get('/{id}', response_model=AIModelResponse)
async def get_ai_model(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:read')),
    ],
) -> AIModelResponse:
    """Get one model.

    Parameters:
        id: Model id.

    Returns:
        The model with its provider and allowed teams.

    Raises:
        404: No such model.

    """
    _ = auth
    return await _fetch_response(db, org_id, id)


async def _fetch_response(
    db: graph.Graph, org_id: str, id: str
) -> AIModelResponse:
    """Read one model of the organization or raise 404."""
    records = await db.execute(
        _GET_QUERY, {'id': id, 'org_id': org_id}, ['m', 'p', 'o', 't']
    )
    responses = _rows_to_responses(records)
    if not responses:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI model with id {id!r} not found',
        )
    return responses[0]


async def _persist(db: graph.Graph, node: models.AIModel) -> None:
    """Write a validated model's properties and stamp ``updated_at``.

    Raises:
        fastapi.HTTPException: 404 when the model is gone, 409 when the
            slug collides.

    """
    node.updated_at = datetime.datetime.now(datetime.UTC)
    props = node.model_dump(
        mode='json',
        exclude={
            'provider',
            'allowed_teams',
            'organization',
            'id',
            'created_at',
        },
    )
    set_stmt = set_clause('m', props)
    query = f'MATCH (m:AIModel {{{{id: {{id}}}}}}) {set_stmt} RETURN m'
    with conflict_on_unique_violation(
        f'AI model with slug {node.slug!r} already exists'
    ):
        records = await db.execute(query, {**props, 'id': node.id}, ['m'])
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI model with id {node.id!r} not found',
        )


@ai_models_router.patch('/{id}', response_model=AIModelResponse)
async def patch_ai_model(
    org_id: OrgId,
    id: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:update')),
    ],
) -> AIModelResponse:
    """Partially update a model using JSON Patch (RFC 6902).

    ``provider_id`` and ``allowed_team_ids`` are patchable alongside the
    properties; the team list is replaced as a set, so patching it to
    ``[]`` removes every ``ALLOWED_FOR`` edge. Patching ``access_scope``
    to ``organization`` clears them too, whatever the team list holds.

    Parameters:
        id: Model id.
        operations: JSON Patch operations.

    Returns:
        The updated model.

    Raises:
        400: Invalid patch or a read-only path.
        404: No such model or new provider in the organization.
        409: The new slug or ``model_id`` collides.
        422: A team does not exist in the organization, ``restricted``
            was left with no teams, or the patched values are invalid.

    """
    _ = auth
    current_response = await _fetch_response(db, org_id, id)
    document: dict[str, typing.Any] = current_response.model_dump(
        mode='json',
        include={*_PATCHABLE_FIELDS, 'provider_id'},
    )
    document['allowed_team_ids'] = [
        team.id for team in current_response.allowed_teams
    ]
    patched = json_patch.apply_patch(document, operations, _READONLY_PATHS)

    provider_id = str(
        patched.get('provider_id') or current_response.provider_id
    )
    provider = await ai_providers.fetch_provider(db, org_id, provider_id)
    try:
        team_ids = _TEAM_IDS.validate_python(
            patched.get('allowed_team_ids') or []
        )
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'allowed_team_ids must be a list of ids: {e.errors()}',
        ) from e
    teams = await _resolve_teams(db, org_id, team_ids)
    node = _build(
        {k: v for k, v in patched.items() if k in _PATCHABLE_FIELDS},
        provider,
    )
    _validate_access(node.access_scope, teams)
    teams = _teams_for_scope(node.access_scope, teams)
    node.id = id
    node.created_at = current_response.created_at or node.created_at

    if node.slug != current_response.slug:
        await _assert_slug_free(db, org_id, node.slug, exclude_id=id)
    if (
        node.model_id != current_response.model_id
        or provider.id != current_response.provider_id
    ):
        await _assert_model_id_free(
            db, provider.id, node.model_id, exclude_id=id
        )

    await _persist(db, node)
    if provider.id != current_response.provider_id:
        params = {'id': id, 'provider_id': provider.id}
        await db.execute(_LINK_PROVIDER_QUERY, params, ['id'])
        await db.execute(_UNLINK_OTHER_PROVIDERS_QUERY, params, [])
    await _replace_team_edges(db, id, teams)
    return _to_response(node, provider.id, provider.name, teams)


@ai_models_router.delete('/{id}', status_code=204)
async def delete_ai_model(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    store: workflows.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:delete')),
    ],
) -> None:
    """Delete a model.

    Parameters:
        id: Model id.

    Raises:
        404: No such model.
        409: The model is the default model of an organization or a
            team, or a ``model_decision`` step of a workflow names it
            (see :meth:`~imbi.api.workflows.WorkflowStore.model_references`).

    """
    _ = auth
    records = await db.execute(
        _SLUG_QUERY, {'id': id, 'org_id': org_id}, ['slug']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI model with id {id!r} not found',
        )
    slug = str(graph.parse_agtype(records[0]['slug']))
    records = await db.execute(
        _DEFAULT_OF_QUERY, {'id': id, 'org_id': org_id}, ['slug']
    )
    if records:
        names = sorted(str(graph.parse_agtype(r['slug'])) for r in records)
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'AI model {id!r} is the default model of '
                f'{", ".join(names)}; choose another default first'
            ),
        )
    # A save between this check and the delete can still add a
    # reference; workflow validation then reports the missing model.
    used = await store.model_references(org_id, [id, slug])
    if used:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'AI model {slug!r} is used by the workflow'
                f'{"" if len(used) == 1 else "s"} {", ".join(used)}; '
                'remove it from them first'
            ),
        )
    query: typing.LiteralString = """
    MATCH (m:AIModel {{id: {id}}})
          -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
    DETACH DELETE m
    RETURN m
    """
    records = await db.execute(query, {'id': id, 'org_id': org_id})
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI model with id {id!r} not found',
        )


@ai_provider_imports_router.post(
    '/{id}/import-models',
    response_model=ImportResult,
    status_code=201,
    responses={
        200: {
            'model': ImportResult,
            'description': 'Each model is in the catalog; none is created.',
        },
    },
)
async def import_ai_models(
    org_id: OrgId,
    id: str,
    data: ImportModelsRequest,
    response: fastapi.Response,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:create')),
    ],
) -> ImportResult:
    """Create models from a discovery result.

    Every imported model lands enabled, ``chat``, and available to
    everyone;
    an admin narrows it afterwards. A ``model_id`` the provider already
    serves is reported in ``skipped`` rather than failing the batch, so
    re-importing after adding one model is not an error. Each model
    takes the LiteLLM list prices it has; when the price file cannot be
    downloaded, the models are imported without prices.

    Answers 201 when at least one model was created and 200 when every
    requested model was skipped, since nothing came into existence.

    Parameters:
        id: Provider id.
        data: The models selected from the discovery result.

    Returns:
        The models created, and the ``model_id`` values skipped.

    Raises:
        404: No such provider in the organization.

    """
    _ = auth
    provider = await ai_providers.fetch_provider(db, org_id, id)
    try:
        table = await prices.fetch()
    except discovery.DiscoveryError as exc:
        LOGGER.warning('Importing AI models without LiteLLM prices: %s', exc)
        table = {}
    existing = await _existing_model_ids(db, provider.id)
    taken = await _taken_slugs(db, org_id)

    created: list[AIModelResponse] = []
    skipped: list[str] = []
    for item in data.models:
        if item.model_id in existing:
            skipped.append(item.model_id)
            continue
        name = item.display_name or item.model_id
        slug = _unique_slug(slugify.slugify(name) or 'model', taken)
        match = prices.lookup(table, item.model_id, provider.driver)
        synced = match[1] if match else {}
        node = _build(
            {
                'name': name,
                'slug': slug,
                'model_id': item.model_id,
                'context_window': item.context_window,
                'max_output_tokens': item.max_output_tokens,
                **{k: v for k, v in synced.items() if v is not None},
            },
            provider,
        )
        created.append(await _insert(db, node, provider, []))
        existing.add(item.model_id)
        taken.add(slug)
    if not created:
        response.status_code = 200
    return ImportResult(created=created, skipped=skipped)


def _unique_slug(base: str, taken: set[str]) -> str:
    """Return ``base``, or ``base-2``/``base-3``/... if it is taken."""
    if base not in taken:
        return base
    suffix = 2
    while f'{base}-{suffix}' in taken:
        suffix += 1
    return f'{base}-{suffix}'


_EXISTING_IDS_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:SERVED_BY]->(:AIProvider {{id: {provider_id}}})
RETURN m.model_id AS model_id
"""

_TAKEN_SLUGS_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN m.slug AS slug
"""


async def _existing_model_ids(db: graph.Graph, provider_id: str) -> set[str]:
    """Return the ``model_id`` values the provider already serves."""
    records = await db.execute(
        _EXISTING_IDS_QUERY, {'provider_id': provider_id}, ['model_id']
    )
    return {
        str(value)
        for value in (
            graph.parse_agtype(record['model_id']) for record in records
        )
        if value
    }


async def _taken_slugs(db: graph.Graph, org_id: str) -> set[str]:
    """Return every model slug already in use in the organization."""
    records = await db.execute(
        _TAKEN_SLUGS_QUERY, {'org_id': org_id}, ['slug']
    )
    return {
        str(value)
        for value in (graph.parse_agtype(record['slug']) for record in records)
        if value
    }


class PriceSyncField(pydantic.BaseModel):
    """One price that differs: the catalog value and the LiteLLM value."""

    field: str
    current: decimal.Decimal | None
    litellm: decimal.Decimal


class PriceSyncModel(pydantic.BaseModel):
    """A catalog model with prices that differ from LiteLLM."""

    id: str
    name: str
    provider_name: str
    litellm_key: str
    fields: list[PriceSyncField]


class PriceSyncPreview(pydantic.BaseModel):
    """The differing catalog prices next to the LiteLLM list prices.

    ``up_to_date`` counts the matched models with nothing to change;
    ``unmatched`` names the models with no priced LiteLLM entry.
    """

    models: list[PriceSyncModel]
    up_to_date: int
    unmatched: list[str]


class PriceSyncApplyItem(pydantic.BaseModel):
    """One model to sync. ``overwrite`` lets a set price change."""

    id: str
    overwrite: bool = False


class PriceSyncApplyRequest(pydantic.BaseModel):
    """Request body for applying LiteLLM prices."""

    models: list[PriceSyncApplyItem] = pydantic.Field(min_length=1)


class PriceSyncApplyResult(pydantic.BaseModel):
    """The ids of the models written, and of the requested models that
    are unknown, have no LiteLLM match, or had nothing to change."""

    updated: list[str]
    skipped: list[str]


_PRICE_SYNC_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
MATCH (m)-[:SERVED_BY]->(p:AIProvider)
RETURN m, p, o
"""


async def _fetch_prices() -> dict[str, prices.Prices]:
    """Return the LiteLLM prices, or raise a sanitized 502."""
    try:
        return await prices.fetch()
    except discovery.DiscoveryError as exc:
        raise fastapi.HTTPException(status_code=502, detail=str(exc)) from exc


async def _price_rows(
    db: graph.Graph, org_id: str
) -> list[tuple[models.AIModel, tuple[str, prices.Prices] | None]]:
    """Pair every model of the org with its LiteLLM match, if any."""
    table = await _fetch_prices()
    rows: list[tuple[models.AIModel, tuple[str, prices.Prices] | None]] = []
    for record in await db.execute(
        _PRICE_SYNC_QUERY, {'org_id': org_id}, ['m', 'p', 'o']
    ):
        props, provider_props = (
            _props(record.get('m')),
            _props(record.get('p')),
        )
        if props is None or provider_props is None:
            continue
        node = parse_model(
            props, provider_props, graph.parse_agtype(record['o'])
        )
        rows.append(
            (node, prices.lookup(table, node.model_id, node.provider.driver))
        )
    return sorted(rows, key=lambda row: row[0].name.lower())


def _current_prices(node: models.AIModel) -> prices.Prices:
    return {field: getattr(node, field) for field in prices.FIELDS}


@ai_models_router.post('/price-sync/preview', response_model=PriceSyncPreview)
async def preview_price_sync(
    org_id: OrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:update')),
    ],
) -> PriceSyncPreview:
    """Compare catalog prices with the LiteLLM list prices.

    Nothing is written. A model matches on its exact ``model_id``, or on
    ``<driver>/<model_id>`` for the ``anthropic`` and ``openai`` drivers.
    Only the models and the prices that differ are returned.

    Raises:
        502: The LiteLLM price file could not be downloaded.

    """
    _ = auth
    preview = PriceSyncPreview(models=[], up_to_date=0, unmatched=[])
    for node, match in await _price_rows(db, org_id):
        if match is None:
            preview.unmatched.append(node.name)
            continue
        key, synced = match
        current = _current_prices(node)
        differing = prices.plan_update(current, synced, overwrite=True)
        if not differing:
            preview.up_to_date += 1
            continue
        preview.models.append(
            PriceSyncModel(
                id=node.id,
                name=node.name,
                provider_name=node.provider.name,
                litellm_key=key,
                fields=[
                    PriceSyncField(
                        field=field, current=current[field], litellm=value
                    )
                    for field, value in differing.items()
                ],
            )
        )
    return preview


@ai_models_router.post(
    '/price-sync/apply', response_model=PriceSyncApplyResult
)
async def apply_price_sync(
    org_id: OrgId,
    data: PriceSyncApplyRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:update')),
    ],
) -> PriceSyncApplyResult:
    """Write LiteLLM list prices to the requested models.

    A missing price is filled. A set price that differs changes only
    when the request sets ``overwrite`` for that model, because a
    contract rate can differ from the list price.

    Raises:
        502: The LiteLLM price file could not be downloaded.

    """
    _ = auth
    overwrite = {item.id: item.overwrite for item in data.models}
    result = PriceSyncApplyResult(updated=[], skipped=[])
    for node, match in await _price_rows(db, org_id):
        if node.id not in overwrite:
            continue
        changes = (
            prices.plan_update(
                _current_prices(node), match[1], overwrite=overwrite[node.id]
            )
            if match
            else {}
        )
        if not changes:
            continue
        payload = node.model_dump(
            exclude={'provider', 'allowed_teams', 'organization', 'org_id'}
        )
        await _persist(db, _build({**payload, **changes}, node.provider))
        LOGGER.info(
            'Synced LiteLLM prices for AI model %s: %s',
            node.id,
            ', '.join(sorted(changes)),
        )
        result.updated.append(node.id)
    result.skipped = [i for i in overwrite if i not in result.updated]
    return result


__all__ = [
    'AIModelResponse',
    'ai_models_router',
    'ai_provider_imports_router',
]
