"""CRUD for the configured LLM providers of an organization.

A provider belongs to one organization (ADR 0018) and is served under
``/organizations/{org_slug}/ai-providers``. The caller must be a member
of the organization, and each permission check uses the role of the
caller in that organization. A provider of another organization is
not found (404). ``slug`` is unique in the organization.

An :class:`imbi.common.models.AIProvider` is one configured instance of
a *driver* — the drivers themselves are static code
(:mod:`imbi.common.llm.drivers`) exposed by ``GET /ai-provider-drivers``,
not graph nodes, so adding a driver is a release rather than a backfill.

The provider's API key is accepted as plaintext, encrypted immediately
via :mod:`imbi.common.auth.encryption`, and persisted only as
``credentials_encrypted``. It is never returned, echoed, or logged.
Responses carry ``has_credentials``, ``credential_hint`` (the last four
characters, stored in the clear at write time so an admin can tell two
keys apart) and ``credential_updated_at``.

A provider of a WIF driver can use workload identity instead of a key
(WIF plan 4.6, O7): it names an organization, and imbi-api mints a
short-lived token with the identity source of that organization
(:mod:`imbi.api.llm.tokens`). A key and workload identity are exclusive.
``POST /ai-providers/token`` gives the assistant and the slackbot the
token of their fixed provider, or of a catalog provider in an
organization of the user they call the model for. That route is not in
an organization: ``IMBI_AI_PROVIDER_<SERVICE>`` names the fixed provider
as ``<org-slug>/<provider-slug>``. It is deprecated: the assistant and
the slackbot now call models through ``POST /ai/v1/messages`` (#1046).
It stays for one release, for the containers of the previous release
during a rolling deploy, and is removed in the next release.
"""

import datetime
import http
import logging
import typing

import fastapi
import pydantic
import slugify

from imbi.api import secret_broker, settings
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.llm import generate as llm_generate
from imbi.api.llm import tokens
from imbi.api.secret_broker import identity
from imbi.common import graph, models
from imbi.common import patch as json_patch
from imbi.common.auth import permissions as common_permissions
from imbi.common.auth.encryption import (
    encrypt_config_value,
)
from imbi.common.llm import discovery, drivers, generate
from imbi.common.llm import resolve as llm_resolve
from imbi.common.plugins import identity as plugin_identity
from imbi.common.prompts import resolve as prompt_resolve

LOGGER = logging.getLogger(__name__)

ai_provider_drivers_router = fastapi.APIRouter(
    prefix='/ai-provider-drivers',
    tags=['AI Models'],
)

ai_providers_router = fastapi.APIRouter(
    tags=['AI Models'],
    dependencies=[fastapi.Depends(organizations.member_org_id)],
)

#: ``POST /ai-providers/token``, for the services. Not in an
#: organization.
ai_provider_tokens_router = fastapi.APIRouter(
    prefix='/ai-providers',
    tags=['AI Models'],
)

OrgId = organizations.MemberOrgId

AuthKind = typing.Literal['api_key', 'iam', 'none', 'workload_identity']

#: Provider fields an admin may set through create / patch. Everything
#: else on the node is either identity (``id``), timestamps, or
#: credential state, which only the credentials routes may touch.
_PATCHABLE_FIELDS: tuple[str, ...] = (
    'name',
    'slug',
    'description',
    'icon',
    'driver',
    'base_url',
    'enabled',
    'region',
    'project_id',
    'allow_insecure_http',
    'use_platform_credentials',
)

#: Paths a patch may not target. Credential state is reachable only
#: through the credentials routes, which carry their own permission, and
#: the derived fields are computed per response. Without these a patch
#: aimed at one of them would be dropped silently and answered 200,
#: which reads as "applied".
_READONLY_PATHS: frozenset[str] = json_patch.READONLY_PATHS | frozenset(
    [
        '/auth_kind',
        '/credential_hint',
        '/credential_updated_at',
        '/credentials_encrypted',
        '/enabled_model_count',
        '/has_credentials',
        '/is_builtin_driver',
        '/model_count',
        '/workload_identity',
    ]
)


class AIProviderCreate(pydantic.BaseModel):
    """Request body for configuring a provider.

    ``api_key`` is write-only plaintext: it is encrypted before the node
    is persisted and never appears in a response.
    """

    name: str
    driver: models.AIProviderDriver
    slug: str | None = None
    base_url: str | None = None
    description: str | None = None
    icon: str | None = None
    enabled: bool = True
    region: str | None = None
    project_id: str | None = None
    api_key: str | None = None
    #: Needs ``ai_model:credentials``; ``openai_compatible`` only.
    allow_insecure_http: bool = False
    #: Platform administrators only; ``bedrock`` only.
    use_platform_credentials: bool = False


class AIProviderResponse(pydantic.BaseModel):
    """A configured provider, with credential state but no credential."""

    id: str
    name: str
    slug: str
    description: str | None = None
    icon: str | None = None
    driver: models.AIProviderDriver
    base_url: str | None = None
    enabled: bool = True
    region: str | None = None
    project_id: str | None = None
    allow_insecure_http: bool = False
    use_platform_credentials: bool = False
    auth_kind: AuthKind = 'none'
    workload_identity: models.AIProviderWorkloadIdentity | None = None
    has_credentials: bool = False
    credential_hint: str | None = None
    credential_updated_at: datetime.datetime | None = None
    model_count: int = 0
    enabled_model_count: int = 0
    is_builtin_driver: bool = True
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


class AIProviderCredentials(pydantic.BaseModel):
    """Request body for setting a provider's API key."""

    api_key: str = pydantic.Field(min_length=1)


class AIProviderWorkloadIdentityPut(pydantic.BaseModel):
    """Request body for the workload identity of a provider.

    ``target`` holds the vendor ids. The identity source of the
    organization of the provider signs the JWT.
    """

    target: dict[str, typing.Any]


class DiscoveredModel(pydantic.BaseModel):
    """One model reported by a provider's list-models API."""

    model_config = pydantic.ConfigDict(protected_namespaces=())

    model_id: str
    display_name: str
    created_at: datetime.datetime | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    already_configured: bool = False


class DiscoveryResponse(pydantic.BaseModel):
    """Result of pulling a provider's model list."""

    models: list[DiscoveredModel]
    fetched_at: datetime.datetime


def auth_kind(
    driver: str,
    has_credentials: bool,
    workload_identity: bool,
    platform_credentials: bool,
) -> AuthKind:
    """Derive how a provider authenticates.

    Workload identity and a stored key are exclusive; either one wins.
    Otherwise a driver that can authenticate from ambient cloud
    credentials reports ``iam``: ``vertex``, and ``bedrock`` when
    ``platform_credentials`` (``use_platform_credentials``) is set.
    Everything else reports ``none`` — which the UI renders as "not
    configured yet".
    """
    if workload_identity:
        return 'workload_identity'
    if has_credentials:
        return 'api_key'
    info = drivers.get_driver(driver)
    if info is None or not info.supports_iam:
        return 'none'
    return 'iam' if platform_credentials or not info.ambient_auth else 'none'


def to_response(
    node: models.AIProvider,
    model_count: int = 0,
    enabled_model_count: int = 0,
) -> AIProviderResponse:
    """Build a credential-free response from a persisted provider."""
    has_credentials = node.credentials_encrypted is not None
    return AIProviderResponse(
        id=node.id,
        name=node.name,
        slug=node.slug,
        description=node.description,
        icon=None if node.icon is None else str(node.icon),
        driver=node.driver,
        base_url=node.base_url,
        enabled=node.enabled,
        region=node.region,
        project_id=node.project_id,
        allow_insecure_http=node.allow_insecure_http,
        use_platform_credentials=node.use_platform_credentials,
        auth_kind=auth_kind(
            node.driver,
            has_credentials,
            node.workload_identity is not None,
            node.use_platform_credentials,
        ),
        workload_identity=node.workload_identity,
        has_credentials=has_credentials,
        credential_hint=node.credential_hint,
        credential_updated_at=node.credential_updated_at,
        model_count=model_count,
        enabled_model_count=enabled_model_count,
        is_builtin_driver=node.driver != 'openai_compatible',
        created_at=node.created_at,
        updated_at=node.updated_at,
    )


_LIST_QUERY: typing.LiteralString = """
MATCH (p:AIProvider)-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
RETURN p, o
"""

_SERVICE_QUERY: typing.LiteralString = """
MATCH (p:AIProvider {{slug: {slug}}})
      -[:BELONGS_TO]->(o:Organization {{slug: {org}}})
RETURN p, o
"""

_SLUG_TAKEN_QUERY: typing.LiteralString = """
MATCH (p:AIProvider {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN p.id AS id
"""

_COUNTS_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:SERVED_BY]->(p:AIProvider)
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN p.id AS provider_id, m.enabled AS enabled
"""


async def model_counts(
    db: graph.Graph, org_id: str
) -> dict[str, tuple[int, int]]:
    """Return ``{provider_id: (model_count, enabled_model_count)}``.

    Counted in Python from one flat row set rather than with Cypher
    aggregation: AGE drops ``ORDER BY`` ahead of an aggregate and the
    volume here is a handful of rows.
    """
    records = await db.execute(
        _COUNTS_QUERY, {'org_id': org_id}, ['provider_id', 'enabled']
    )
    counts: dict[str, tuple[int, int]] = {}
    for record in records:
        provider_id = graph.parse_agtype(record['provider_id'])
        if not provider_id:
            continue
        total, enabled = counts.get(str(provider_id), (0, 0))
        is_enabled = bool(graph.parse_agtype(record['enabled']))
        counts[str(provider_id)] = (total + 1, enabled + int(is_enabled))
    return counts


async def fetch_provider(
    db: graph.Graph, org_id: str, id: str
) -> models.AIProvider:
    """Fetch a provider of the organization or raise 404."""
    provider = await llm_resolve.find_provider(db, org_id, id)
    if provider is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI provider with id {id!r} not found',
        )
    return provider


async def fetch_service_provider(
    db: graph.Graph, ref: str
) -> models.AIProvider:
    """Fetch the provider ``<org-slug>/<provider-slug>`` or raise 404."""
    org, _, slug = ref.partition('/')
    records = await db.execute(
        _SERVICE_QUERY, {'org': org, 'slug': slug}, ['p', 'o']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'AI provider {ref!r} not found'
        )
    return llm_resolve.parse_provider(records[0])


async def _assert_slug_free(
    db: graph.Graph, org_id: str, slug: str, exclude_id: str | None = None
) -> None:
    """Raise 409 when another provider of the org has ``slug``."""
    records = await db.execute(
        _SLUG_TAKEN_QUERY, {'slug': slug, 'org_id': org_id}, ['id']
    )
    for record in records:
        existing = graph.parse_agtype(record['id'])
        if existing and str(existing) != exclude_id:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'AI provider with slug {slug!r} already exists',
            )


_MODEL_TYPES_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:SERVED_BY]->(:AIProvider {{id: {id}}})
RETURN m.model_type AS model_type
"""


async def _assert_driver_serves_models(
    db: graph.Graph, provider_id: str, driver: str
) -> None:
    """Raise 409 when ``driver`` cannot serve a model of the provider.

    A provider keeps its models when its driver changes, so the new
    driver must serve the model type of each one.
    """
    info = drivers.get_driver(driver)
    supported = info.model_types if info else ('generative',)
    records = await db.execute(
        _MODEL_TYPES_QUERY, {'id': provider_id}, ['model_type']
    )
    for record in records:
        model_type = graph.parse_agtype(record['model_type']) or 'generative'
        if model_type not in supported:
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'Driver {driver!r} does not serve {model_type!r} '
                    'models; change or move those models first'
                ),
            )


#: The provider fields that control where the key goes, or with which
#: credentials. A change of one needs ``ai_model:credentials``, and of
#: ``use_platform_credentials`` a platform administrator.
_GUARDED_FIELDS: tuple[str, ...] = (
    'allow_insecure_http',
    'base_url',
    'driver',
    'use_platform_credentials',
)
#: The values a new provider is compared with (not ``driver``: a new
#: provider sends no stored key anywhere yet).
_NEW_PROVIDER: dict[str, typing.Any] = {
    'allow_insecure_http': False,
    'base_url': None,
    'use_platform_credentials': False,
}


def _check_guarded(
    auth: permissions.AuthContext,
    existing: models.AIProvider | None,
    node: models.AIProvider,
) -> None:
    """Refuse a change of a field of :data:`_GUARDED_FIELDS` that the
    caller may not make. ``existing`` is ``None`` for a create.

    ``use_platform_credentials`` lets the provider use the AWS
    credentials of the Imbi process. Those belong to the installation,
    so an organization role, even an administrator role, does not give
    the right: ``is_admin`` of the user does, which only the
    installation operator sets.
    """
    before = (
        _NEW_PROVIDER
        if existing is None
        else {field: getattr(existing, field) for field in _GUARDED_FIELDS}
    )
    changed = [f for f in before if before[f] != getattr(node, f)]
    platform = 'use_platform_credentials' in changed
    if (
        auth.is_admin
        or not changed
        or (not platform and 'ai_model:credentials' in auth.permissions)
    ):
        return
    raise fastapi.HTTPException(
        status_code=403,
        detail=f'Changing {", ".join(changed)} needs '
        + (
            'a platform administrator'
            if platform
            else 'the permission ai_model:credentials'
        ),
    )


def _build(payload: dict[str, typing.Any]) -> models.AIProvider:
    """Validate provider properties into a node or raise 422."""
    try:
        node = models.AIProvider(**payload)
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Validation error: {e.errors()}',
        ) from e
    try:
        drivers.check_location(node.driver, node.region, node.project_id)
    except ValueError as e:
        raise fastapi.HTTPException(status_code=422, detail=str(e)) from e
    return node


#: A hint is only stored for keys long enough that four trailing
#: characters cannot reconstruct a meaningful part of the secret.
MIN_HINTABLE_KEY_LENGTH = 8


def credential_hint(api_key: str) -> str | None:
    """Return the stored hint for ``api_key`` (its last four chars).

    A key shorter than :data:`MIN_HINTABLE_KEY_LENGTH` gets no hint at
    all: four characters of an eight-character secret is half of it, and
    the hint is stored and returned in the clear.
    """
    if len(api_key) < MIN_HINTABLE_KEY_LENGTH:
        return None
    return api_key[-4:]


@ai_provider_drivers_router.get('', response_model=list[drivers.DriverInfo])
async def list_ai_provider_drivers(
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:read')),
    ],
) -> list[drivers.DriverInfo]:
    """List the provider drivers this build knows how to talk to.

    Returns:
        The static driver catalog, in display order.

    """
    _ = auth
    return list(drivers.DRIVERS)


@ai_providers_router.get('/', response_model=list[AIProviderResponse])
async def list_ai_providers(
    org_id: OrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:read')),
    ],
) -> list[AIProviderResponse]:
    """List the configured providers, ordered by name.

    Returns:
        Every configured provider, without credentials.

    """
    _ = auth
    records = await db.execute(_LIST_QUERY, {'org_id': org_id}, ['p', 'o'])
    counts = await model_counts(db, org_id)
    responses = [
        to_response(node, *counts.get(node.id, (0, 0)))
        for node in (llm_resolve.parse_provider(record) for record in records)
    ]
    return sorted(responses, key=lambda r: r.name.lower())


@ai_providers_router.post(
    '/', response_model=AIProviderResponse, status_code=201
)
async def create_ai_provider(
    org_id: OrgId,
    data: AIProviderCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:create')),
    ],
) -> AIProviderResponse:
    """Configure a provider.

    Parameters:
        data: Provider configuration. ``api_key`` is plaintext and is
            encrypted before persistence.

    Returns:
        The created provider, without credentials.

    Raises:
        403: ``allow_insecure_http`` or a ``base_url`` without
            ``ai_model:credentials``, or ``use_platform_credentials``
            from a caller that is not a platform administrator.
        409: A provider of the organization has the same slug.
        422: Invalid configuration (bad ``base_url``,
            ``openai_compatible`` without one, or
            ``allow_insecure_http`` with another driver).

    """
    payload = data.model_dump(exclude={'api_key', 'slug'})
    payload['slug'] = data.slug or slugify.slugify(data.name)
    # The membership check found the organization.
    (payload['organization'],) = await db.match(
        models.Organization, {'id': org_id}
    )
    payload['org_id'] = org_id
    node = _build(payload)
    _check_guarded(auth, None, node)
    if data.api_key:
        node.credentials_encrypted = encrypt_config_value(data.api_key)
        node.credential_hint = credential_hint(data.api_key)
        node.credential_updated_at = datetime.datetime.now(datetime.UTC)

    await _assert_slug_free(db, org_id, node.slug)

    now = datetime.datetime.now(datetime.UTC)
    node.created_at = now
    node.updated_at = now
    props = node.model_dump(mode='json', exclude={'organization'})
    query = (
        f'MATCH (o:Organization {{{{id: {{org_id}}}}}})'
        f' CREATE (p:AIProvider {props_template(props)})'
        f' CREATE (p)-[:BELONGS_TO]->(o)'
        f' RETURN p, o'
    )
    with conflict_on_unique_violation(
        f'AI provider with slug {node.slug!r} already exists'
    ):
        records = await db.execute(query, props, ['p', 'o'])
    if not records:
        raise fastapi.HTTPException(
            status_code=500, detail='AI provider create returned no row'
        )
    return to_response(llm_resolve.parse_provider(records[0]))


@ai_providers_router.get('/{id}', response_model=AIProviderResponse)
async def get_ai_provider(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:read')),
    ],
) -> AIProviderResponse:
    """Get one configured provider.

    Parameters:
        id: Provider id.

    Returns:
        The provider, without credentials.

    Raises:
        404: No such provider.

    """
    _ = auth
    node = await fetch_provider(db, org_id, id)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(node.id, (0, 0)))


@ai_providers_router.patch('/{id}', response_model=AIProviderResponse)
async def patch_ai_provider(
    org_id: OrgId,
    id: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:update')),
    ],
) -> AIProviderResponse:
    """Partially update a provider using JSON Patch (RFC 6902).

    Only the configuration fields are patchable; credentials are
    reachable solely through the credentials routes, which carry their
    own permission.

    Parameters:
        id: Provider id.
        operations: JSON Patch operations.

    Returns:
        The updated provider, without credentials.

    Raises:
        400: Invalid patch or a read-only path.
        403: A change of ``allow_insecure_http``, ``base_url``, or
            ``driver`` without ``ai_model:credentials``, or of
            ``use_platform_credentials`` from a caller that is not a
            platform administrator.
        404: No such provider.
        409: The new slug is taken, the new driver does not serve
            the model type of a model of this provider, or another
            write changed the provider after the read.
        422: The patched configuration is invalid.

    """
    existing = await fetch_provider(db, org_id, id)
    current = {field: getattr(existing, field) for field in _PATCHABLE_FIELDS}
    current['icon'] = None if existing.icon is None else str(existing.icon)
    patched = json_patch.apply_patch(current, operations, _READONLY_PATHS)
    node = _build(
        {
            **{k: v for k, v in patched.items() if k in _PATCHABLE_FIELDS},
            'organization': existing.organization,
            'org_id': org_id,
        }
    )
    _check_guarded(auth, existing, node)
    node.id = existing.id
    node.created_at = existing.created_at
    # persist() writes only while the stored one is still this one.
    node.updated_at = existing.updated_at
    node.credentials_encrypted = existing.credentials_encrypted
    node.credential_hint = existing.credential_hint
    node.credential_updated_at = existing.credential_updated_at
    # The target is specific to the vendor of the driver.
    if (
        existing.workload_identity is not None
        and node.driver != existing.driver
    ):
        raise fastapi.HTTPException(
            status_code=422,
            detail='Remove workload identity before changing the driver',
        )
    node.workload_identity = existing.workload_identity
    # The validators check workload identity against the new driver and
    # base_url.
    node = _build(node.model_dump())

    if node.slug != existing.slug:
        await _assert_slug_free(db, org_id, node.slug, exclude_id=id)
    if node.driver != existing.driver:
        await _assert_driver_serves_models(db, id, node.driver)
    node = await persist(db, node)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(id, (0, 0)))


@ai_providers_router.delete('/{id}', status_code=204)
async def delete_ai_provider(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:delete')),
    ],
) -> None:
    """Delete a provider that serves no models.

    There is deliberately no cascade: models outlive the provider row an
    operator happens to be editing, so they must be deleted or moved
    first.

    Parameters:
        id: Provider id.

    Raises:
        404: No such provider.
        409: The provider still serves models.

    """
    _ = auth
    await fetch_provider(db, org_id, id)
    counts = await model_counts(db, org_id)
    total = counts.get(id, (0, 0))[0]
    if total:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'AI provider {id!r} still serves {total} model(s); '
                f'delete or move them first'
            ),
        )
    query: typing.LiteralString = """
    MATCH (p:AIProvider {{id: {id}}})
          -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
    DETACH DELETE p
    RETURN p
    """
    records = await db.execute(query, {'id': id, 'org_id': org_id})
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'AI provider with id {id!r} not found',
        )


@ai_providers_router.put(
    '/{id}/credentials', response_model=AIProviderResponse
)
async def set_ai_provider_credentials(
    org_id: OrgId,
    id: str,
    data: AIProviderCredentials,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('ai_model:credentials')
        ),
    ],
) -> AIProviderResponse:
    """Set or replace a provider's API key.

    The plaintext key is encrypted immediately and never echoed; only
    its last four characters are retained, as ``credential_hint``.

    Parameters:
        id: Provider id.
        data: The plaintext API key.

    Returns:
        The provider, with refreshed credential metadata.

    Raises:
        404: No such provider.
        409: Another write changed the provider after the read.

    """
    _ = auth
    node = await fetch_provider(db, org_id, id)
    if node.workload_identity is not None:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'AI provider {id!r} uses workload identity; remove it '
                f'before setting a key'
            ),
        )
    node.credentials_encrypted = encrypt_config_value(data.api_key)
    node.credential_hint = credential_hint(data.api_key)
    node.credential_updated_at = datetime.datetime.now(datetime.UTC)
    LOGGER.info('Replaced credentials for AI provider %s', id)
    node = await persist(db, node)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(id, (0, 0)))


@ai_providers_router.delete(
    '/{id}/credentials', response_model=AIProviderResponse
)
async def delete_ai_provider_credentials(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('ai_model:credentials')
        ),
    ],
) -> AIProviderResponse:
    """Remove a provider's stored API key.

    Parameters:
        id: Provider id.

    Returns:
        The provider, with credential metadata cleared.

    Raises:
        404: No such provider.
        409: Another write changed the provider after the read.

    """
    _ = auth
    node = await fetch_provider(db, org_id, id)
    node.credentials_encrypted = None
    node.credential_hint = None
    node.credential_updated_at = None
    LOGGER.info('Removed credentials for AI provider %s', id)
    node = await persist(db, node)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(id, (0, 0)))


@ai_providers_router.post('/{id}/discover', response_model=DiscoveryResponse)
async def discover_ai_provider_models(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    secrets: secret_broker.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_model:create')),
    ],
) -> DiscoveryResponse:
    """Pull a provider's model list using its stored credentials.

    Doubles as a connection test. Nothing is written: the caller picks
    from the result and posts to ``/import-models``, so the route shares
    that route's ``ai_model:create`` gate. ``ai_model:read`` alone must
    not let every default-role user spend the provider's key against
    an admin-supplied endpoint. Errors from the provider are sanitized to
    a status line so a failing call can never surface the key.

    Parameters:
        id: Provider id.

    Returns:
        The provider's models, each flagged with whether it is already
        configured.

    Raises:
        404: No such provider.
        409: The provider has no stored credentials (a Bedrock
            provider with ``use_platform_credentials`` uses the AWS
            credentials of the process instead).
        422: The driver does not support discovery, or Vertex refused
            to list models for the key.
        502: The provider rejected or failed the call, or no workload
            identity token could be minted.

    """
    _ = auth
    node = await fetch_provider(db, org_id, id)
    info = drivers.get_driver(node.driver)
    if info is None or not info.supports_discovery:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Driver {node.driver!r} does not support discovery',
        )
    base_url = drivers.resolve_base_url(node.driver, node.base_url)

    async def list_with(
        credential: llm_generate.Credential,
    ) -> list[discovery.DiscoveredModel]:
        if credential == llm_generate.Credential():
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'AI provider {id!r} has no stored credentials to '
                    f'discover models with'
                ),
            )
        return await discovery.list_models(
            node.driver,
            credential.key,
            base_url,
            bearer=credential.bearer,
            region=node.region,
            auth=credential.auth,
        )

    try:
        found = await llm_generate.with_credentials(
            secrets,
            node,
            list_with,
            lambda exc: (
                isinstance(exc, discovery.DiscoveryError)
                and exc.status == http.HTTPStatus.UNAUTHORIZED
            ),
        )
    except discovery.DiscoveryRefused as exc:
        raise fastapi.HTTPException(status_code=422, detail=str(exc)) from exc
    except discovery.DiscoveryError as exc:
        raise fastapi.HTTPException(status_code=502, detail=str(exc)) from exc
    except generate.GenerateError as exc:
        raise fastapi.HTTPException(
            status_code=502,
            detail=f'Could not sign the bedrock request ({exc.code})',
        ) from None
    except plugin_identity.IdentityError as exc:
        raise fastapi.HTTPException(
            status_code=502,
            detail=f'No workload identity token: {exc.reason}',
        ) from None

    configured = await _configured_model_ids(db, id)
    return DiscoveryResponse(
        models=[
            DiscoveredModel(
                model_id=item.model_id,
                display_name=item.display_name,
                created_at=item.created_at,
                context_window=item.context_window,
                max_output_tokens=item.max_output_tokens,
                already_configured=item.model_id in configured,
            )
            for item in found
        ],
        fetched_at=datetime.datetime.now(datetime.UTC),
    )


@ai_providers_router.put(
    '/{id}/workload-identity', response_model=AIProviderResponse
)
async def set_ai_provider_workload_identity(
    org_id: OrgId,
    id: str,
    data: AIProviderWorkloadIdentityPut,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('ai_model:credentials')
        ),
    ],
) -> AIProviderResponse:
    """Use workload identity for a provider (WIF plan 4.6, O7).

    The provider uses the identity source of its own organization: each
    organization sets up its own identity. The caller must also have
    ``secret_provider:write`` in the organization. No token is minted
    here.

    Raises:
        403: No ``secret_provider:write`` in the organization.
        404: No such provider.
        409: The provider has a stored key, or
            another write changed the provider after the read.
        422: The driver cannot use workload identity, the provider has a
            ``base_url``, no exchanger is installed for the vendor, or
            the target is not valid.

    """
    node = await fetch_provider(db, org_id, id)
    if node.credentials_encrypted is not None:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'AI provider {id!r} has a stored key; remove it before '
                f'using workload identity'
            ),
        )
    # As require_permission; the member check of the route narrowed
    # the permissions to this organization.
    if not auth.is_admin and 'secret_provider:write' not in auth.permissions:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Permission secret_provider:write is required',
        )
    try:
        vendor = identity.exchanger(node.driver)
    except plugin_identity.IdentityError:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Driver {node.driver!r} cannot use workload identity',
        ) from None
    try:
        target = vendor.validate_target(data.target)
    except plugin_identity.InvalidConfiguration as err:
        raise fastapi.HTTPException(status_code=422, detail=str(err)) from None
    node = _build(
        {
            **node.model_dump(),
            'workload_identity': {'organization_id': org_id, 'target': target},
        }
    )
    LOGGER.info(
        'Set workload identity for AI provider %s (organization %s)',
        id,
        org_id,
    )
    node = await persist(db, node)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(id, (0, 0)))


@ai_providers_router.delete(
    '/{id}/workload-identity', response_model=AIProviderResponse
)
async def delete_ai_provider_workload_identity(
    org_id: OrgId,
    id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('ai_model:credentials')
        ),
    ],
) -> AIProviderResponse:
    """Stop using workload identity for a provider.

    Raises:
        404: No such provider.
        409: Another write changed the provider after the read.

    """
    _ = auth
    node = await fetch_provider(db, org_id, id)
    node.workload_identity = None
    tokens.CACHE.forget(id)
    LOGGER.info('Removed workload identity for AI provider %s', id)
    node = await persist(db, node)
    counts = await model_counts(db, org_id)
    return to_response(node, *counts.get(id, (0, 0)))


class ServiceTokenRequest(pydantic.BaseModel):
    """``failed``: the token that got a ``401``, so it is renewed.

    ``provider`` (``<org-slug>/<provider-slug>``) and ``user`` (an
    email) ask for the token of a catalog provider that the service
    calls for that user. Without them, the provider of the service.
    """

    failed: str | None = None
    provider: str | None = None
    user: str | None = None
    #: The slug of the organization of the call. The slackbot must set
    #: it to the organization of its Slack workspace.
    org: str | None = None


class ServiceToken(pydantic.BaseModel):
    token: str
    expires_at: datetime.datetime


@ai_provider_tokens_router.post(
    '/token', response_model=ServiceToken, include_in_schema=False
)
async def service_token(
    data: ServiceTokenRequest,
    db: graph.Pool,
    secrets: secret_broker.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ai_provider:token')),
    ],
) -> ServiceToken:
    """The access token of an AI Provider, for a calling service.

    Deprecated: the assistant and the slackbot of this release call
    models through ``POST /ai/v1/messages`` (#1046). This route stays
    for one release, for the containers of the previous release during a
    rolling deploy. It is removed in the next release.

    For the assistant and the slackbot (WIF plan 4.6). Without
    ``provider``, the provider comes from ``IMBI_AI_PROVIDER_<SERVICE>``
    (``<org-slug>/<provider-slug>``) for the authenticated service
    account. With ``provider`` and ``user``, it is that catalog provider
    (ADR 0018): an ``anthropic`` provider in an organization of the
    user. Not in the OpenAPI document, so it is not an MCP tool.

    Raises:
        403: The provider is not in an organization of ``user``, is not
            an ``anthropic`` provider, or for the slackbot, is not in
            ``org``, the organization of its Slack workspace.
        404: The caller is not a service with an AI Provider, or the
            provider does not exist.
        422: ``provider`` without ``user``.
        409: The provider does not use workload identity.
        502: No token could be minted.
        503: No token could be minted now; try again.

    """
    if data.provider is not None:
        ref = data.provider
        node = await _user_provider(db, auth, ref, data.user, data.org)
    else:
        ref = (
            settings.get_ai_providers().for_service(auth.service_account.slug)
            if auth.service_account
            else ''
        )
        if not ref:
            raise fastapi.HTTPException(
                status_code=404, detail='No AI provider is set for this caller'
            )
        node = await fetch_service_provider(db, ref)
    if node.workload_identity is None:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'AI provider {ref!r} does not use workload identity',
        )
    if data.failed:
        tokens.CACHE.invalidate(node.id, data.failed)
    try:
        token = await tokens.get(secrets, node)
    except plugin_identity.IdentityError as exc:
        raise fastapi.HTTPException(
            status_code=503 if exc.retryable else 502,
            detail=f'No workload identity token: {exc.reason}',
        ) from None
    return ServiceToken(token=token.token, expires_at=token.expires_at)


#: The services that may ask for the token of a catalog provider for a
#: user. Each is installation-wide, not an account of one organization:
#: a service account that an organization admin makes is not one.
_USER_PROVIDER_SERVICES = frozenset(
    {
        common_permissions.ASSISTANT_ACCOUNT,
        common_permissions.SLACKBOT_ACCOUNT,
    }
)

#: The organization ``org_id`` when a Slack workspace is linked to it.
_SLACK_ORG_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}})
WHERE o.slack_team_id IS NOT NULL
RETURN o.id AS id
"""


async def _user_provider(
    db: graph.Graph,
    auth: permissions.AuthContext,
    ref: str,
    user: str | None,
    org: str | None,
) -> models.AIProvider:
    """The catalog provider ``ref`` that a service calls for ``user``."""
    if (
        auth.service_account is None
        or auth.service_account.slug not in _USER_PROVIDER_SERVICES
    ):
        raise fastapi.HTTPException(
            status_code=404, detail='No AI provider is set for this caller'
        )
    if not user:
        raise fastapi.HTTPException(
            status_code=422, detail='A provider needs the user of the call'
        )
    node = await fetch_service_provider(db, ref)
    if node.organization.id not in await prompt_resolve.member_org_ids(
        db, user
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'AI provider {ref!r} is not in an organization of '
            'the user',
        )
    if node.driver != drivers.ANTHROPIC:
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'AI provider {ref!r} is not an anthropic provider',
        )
    if auth.service_account.slug == common_permissions.SLACKBOT_ACCOUNT and (
        org != node.organization.slug
        or not await db.execute(
            _SLACK_ORG_QUERY, {'org_id': node.organization.id}, ['id']
        )
    ):
        # The slackbot works in the organization of its Slack workspace
        # only, as its user tokens do (#1027).
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'AI provider {ref!r} is not in the organization of the '
            'Slack workspace',
        )
    return node


_CONFIGURED_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:SERVED_BY]->(p:AIProvider {{id: {id}}})
RETURN m.model_id AS model_id
"""


async def _configured_model_ids(db: graph.Graph, provider_id: str) -> set[str]:
    """Return the ``model_id`` values already configured on a provider."""
    records = await db.execute(
        _CONFIGURED_QUERY, {'id': provider_id}, ['model_id']
    )
    found: set[str] = set()
    for record in records:
        value = graph.parse_agtype(record['model_id'])
        if value:
            found.add(str(value))
    return found


async def persist(
    db: graph.Graph, node: models.AIProvider
) -> models.AIProvider:
    """Write a mutated provider back, if no other write came first.

    ``node.updated_at`` is the value that the caller read. The write
    applies only while the stored ``updated_at`` is still that value:
    each write sets it. A write that a stale read authorized cannot then
    put back a value (a guarded field, or a flag) that another caller
    changed after the read.

    Raises:
        409: Another write changed or deleted the provider after the
            read.

    """
    was = node.model_dump(mode='json', include={'updated_at'})['updated_at']
    node.updated_at = datetime.datetime.now(datetime.UTC)
    props = node.model_dump(
        mode='json', exclude={'id', 'created_at', 'organization'}
    )
    set_stmt = set_clause('p', props)
    guard: typing.LiteralString = (
        'WHERE p.updated_at IS NULL '
        if was is None
        else 'WHERE p.updated_at = {was_updated_at} '
    )
    query = (
        f'MATCH (p:AIProvider {{{{id: {{id}}}}}})'
        f'-[:BELONGS_TO]->(o:Organization) {guard}{set_stmt} RETURN p, o'
    )
    with conflict_on_unique_violation(
        f'AI provider with slug {node.slug!r} already exists'
    ):
        records = await db.execute(
            query,
            {**props, 'id': node.id, 'was_updated_at': was},
            ['p', 'o'],
        )
    if not records:
        # Also when the provider was deleted after the read.
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'AI provider {node.id!r} changed during the update; '
            f'read it again and retry',
        )
    return llm_resolve.parse_provider(records[0])


__all__ = [
    'AIProviderResponse',
    'ai_provider_drivers_router',
    'ai_provider_tokens_router',
    'ai_providers_router',
    'fetch_provider',
    'fetch_service_provider',
    'model_counts',
    'to_response',
]
