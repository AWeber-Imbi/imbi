"""Service account management endpoints"""

import datetime
import logging
import typing

import fastapi
import pydantic

from imbi.api import harness, models
from imbi.api.auth import internal_services, permissions, seed
from imbi.api.auth import organizations as org_auth
from imbi.api.endpoints import _helpers
from imbi.common import graph
from imbi.common import patch as json_patch
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

service_accounts_router = fastapi.APIRouter(
    prefix='/service-accounts',
    tags=['Service Accounts'],
    dependencies=[fastapi.Depends(_helpers.guard_internal_service_accounts)],
)

#: Mounted on ``org_router``: the service accounts that the organization
#: in the path owns (``org_id``).
org_service_accounts_router = fastapi.APIRouter(
    prefix='/service-accounts',
    tags=['Service Accounts'],
)

#: Mounted on ``org_service_accounts_router``: the routes of one
#: account, which the organization must own.
org_service_account_router = fastapi.APIRouter(
    prefix='/{slug}',
    dependencies=org_auth.SERVICE_ACCOUNT_MEMBER,
)

_MEMBER_ROLE_QUERY: typing.LiteralString = """
MATCH (:ServiceAccount {{slug: {slug}}})
      -[m:MEMBER_OF]->(:Organization {{slug: {org_slug}}})
RETURN m.role AS role
"""

#: An account in more than one organization has no owner.
_CLEAR_SHARED_OWNER_QUERY: typing.LiteralString = """
MATCH (s:ServiceAccount {{slug: {slug}}})-[:MEMBER_OF]->(o:Organization)
WITH s, count(o) AS orgs
WHERE orgs > 1 AND s.org_id IS NOT NULL
REMOVE s.org_id
RETURN s.slug AS slug
"""

#: Removal from the owning organization ends its ownership.
_CLEAR_REMOVED_OWNER_QUERY: typing.LiteralString = """
MATCH (s:ServiceAccount {{slug: {slug}}})
      -[:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})
WHERE s.org_id = o.id
REMOVE s.org_id
RETURN s.slug AS slug
"""


@service_accounts_router.post(
    '',
    response_model=models.ServiceAccountResponse,
    status_code=201,
)
async def create_service_account(
    sa_create: models.ServiceAccountCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:create')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Create a new service account.

    The slugs of the internal services are reserved: only setup makes
    those accounts, and routes such as the MCP server credentials trust
    them by slug. The organization of the membership owns the account.
    """
    return await _create_service_account(db, sa_create)


async def _create_service_account(
    db: graph.Graph, sa_create: models.ServiceAccountCreate
) -> models.ServiceAccountResponse:
    if sa_create.slug in {s.slug for s in internal_services.INTERNAL_SERVICES}:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Service account slug {sa_create.slug!r} is reserved',
        )
    sa = models.ServiceAccount(
        slug=sa_create.slug,
        display_name=sa_create.display_name,
        description=sa_create.description,
        is_active=sa_create.is_active,
        created_at=datetime.datetime.now(datetime.UTC),
    )

    with _helpers.conflict_on_unique_violation(
        f'Service account with slug {sa.slug!r} already exists',
    ):
        await db.create(sa)

    # Create MEMBER_OF relationship to organization with role
    membership_query: typing.LiteralString = """
    MATCH (s:ServiceAccount {{slug: {slug}}})
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (r:Role {{slug: {role_slug}}})
    MERGE (s)-[m:MEMBER_OF]->(o)
    SET m.role = {role_slug}, s.org_id = o.id
    RETURN o.name AS org_name,
           o.slug AS org_slug,
           r.slug AS role
    """
    records = await db.execute(
        membership_query,
        {
            'slug': sa.slug,
            'org_slug': sa_create.organization_slug,
            'role_slug': sa_create.role_slug,
        },
        ['org_name', 'org_slug', 'role'],
    )
    if not records:
        # Rollback: delete the service account node
        del_query: typing.LiteralString = """
        MATCH (s:ServiceAccount {{slug: {slug}}})
        DETACH DELETE s
        """
        await db.execute(
            del_query,
            {'slug': sa.slug},
        )
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Organization {sa_create.organization_slug!r}'
                f' or role {sa_create.role_slug!r} not found'
            ),
        )

    organizations: list[models.OrgMembership] = []
    for record in records:
        organizations.append(
            models.OrgMembership(
                organization_name=graph.parse_agtype(record['org_name']),
                organization_slug=graph.parse_agtype(record['org_slug']),
                role=graph.parse_agtype(record['role']),
            )
        )

    return models.ServiceAccountResponse(
        slug=sa.slug,
        display_name=sa.display_name,
        description=sa.description,
        is_active=sa.is_active,
        created_at=sa.created_at,
        avatar_url=sa.avatar_url,
        organizations=organizations,
    )


@service_accounts_router.get(
    '', response_model=list[models.ServiceAccountResponse]
)
async def list_service_accounts(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:read')
        ),
    ],
    is_active: bool | None = None,
) -> list[models.ServiceAccountResponse]:
    """List all service accounts."""
    return await _list_accounts(db, {}, is_active)


async def _list_accounts(
    db: graph.Graph, filters: dict[str, typing.Any], is_active: bool | None
) -> list[models.ServiceAccountResponse]:
    """The service accounts that match ``filters``, by slug."""
    if is_active is not None:
        filters = {**filters, 'is_active': is_active}
    nodes = await db.match(
        models.ServiceAccount, filters or None, order_by='slug'
    )
    return [
        models.ServiceAccountResponse(
            slug=sa.slug,
            display_name=sa.display_name,
            description=sa.description,
            is_active=sa.is_active,
            created_at=sa.created_at,
            last_authenticated=sa.last_authenticated,
            avatar_url=sa.avatar_url,
        )
        for sa in nodes
    ]


@service_accounts_router.get(
    '/{slug}', response_model=models.ServiceAccountResponse
)
async def get_service_account(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:read')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Get a service account by slug."""
    results = await db.match(models.ServiceAccount, {'slug': slug})
    sa = results[0] if results else None
    if sa is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Service account {slug!r} not found',
        )

    # Load organization memberships.  A membership with no role grants
    # nothing, so it is returned as null, not as readonly.
    org_query: typing.LiteralString = """
    MATCH (s:ServiceAccount {{slug: {slug}}})
          -[m:MEMBER_OF]->(o:Organization)
    RETURN o.name AS org_name,
           o.slug AS org_slug,
           m.role AS role
    ORDER BY o.name
    """
    records = await db.execute(
        org_query,
        {'slug': slug},
        ['org_name', 'org_slug', 'role'],
    )
    organizations: list[models.OrgMembership] = []
    for record in records:
        organizations.append(
            models.OrgMembership(
                organization_name=graph.parse_agtype(record['org_name']),
                organization_slug=graph.parse_agtype(record['org_slug']),
                role=graph.parse_agtype(record['role']),
            )
        )

    return models.ServiceAccountResponse(
        slug=sa.slug,
        display_name=sa.display_name,
        description=sa.description,
        is_active=sa.is_active,
        created_at=sa.created_at,
        last_authenticated=sa.last_authenticated,
        avatar_url=sa.avatar_url,
        organizations=organizations,
    )


@service_accounts_router.patch(
    '/{slug}', response_model=models.ServiceAccountResponse
)
async def patch_service_account(
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:update')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Partially update a service account using JSON Patch (RFC 6902).

    Parameters:
        slug: Service account slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated service account.

    Raises:
        400: Invalid patch, read-only path, or slug change attempted.
        404: Service account not found.
        422: Patch test failed or validation error.

    """
    results = await db.match(models.ServiceAccount, {'slug': slug})
    existing = results[0] if results else None
    if existing is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Service account {slug!r} not found',
        )

    current = {
        'slug': existing.slug,
        'display_name': existing.display_name,
        'description': existing.description,
        'is_active': existing.is_active,
        'avatar_url': existing.avatar_url,
    }

    patched = json_patch.apply_patch(current, operations)

    if patched.get('slug') != slug:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Service account slug cannot be changed via PATCH',
        )

    try:
        updated = models.ServiceAccount(
            slug=patched['slug'],
            display_name=patched.get('display_name', existing.display_name),
            description=patched.get('description', existing.description),
            is_active=patched.get('is_active', existing.is_active),
            avatar_url=(
                patched['avatar_url']
                if 'avatar_url' in patched
                else existing.avatar_url
            ),
            # None keeps org_id out of the MERGE SET clause. A PATCH
            # must not write back an owner that a concurrent
            # membership change removed.
            org_id=None,
            created_at=existing.created_at,
            last_authenticated=existing.last_authenticated,
        )
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    await db.merge(updated, match_on=['slug'])

    return models.ServiceAccountResponse(
        slug=updated.slug,
        display_name=updated.display_name,
        description=updated.description,
        is_active=updated.is_active,
        avatar_url=updated.avatar_url,
        created_at=updated.created_at,
        last_authenticated=updated.last_authenticated,
    )


@service_accounts_router.delete('/{slug}', status_code=204)
async def delete_service_account(
    slug: str,
    db: graph.Pool,
    runners: harness.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:delete')
        ),
    ],
) -> None:
    """Delete a service account and all related credentials.

    Raises:
        404: No such service account.
        409: ``service_account_in_use``: the service account is the pool
            credential of a runner pool (ADR 0022). Change the pool
            first.

    """
    pools = await runners.pool_names_of_service_account(slug)
    if pools:
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'service_account_in_use',
                'message': (
                    f'Service account {slug!r} registers the runners of '
                    f'the pools {", ".join(pools)}'
                ),
            },
        )
    query: typing.LiteralString = """
    MATCH (s:ServiceAccount {{slug: {slug}}})
    OPTIONAL MATCH (s)<-[:OWNED_BY]-(owned)
    DETACH DELETE owned, s
    RETURN count(s) AS deleted
    """
    records = await db.execute(
        query,
        {'slug': slug},
        ['deleted'],
    )

    deleted = graph.parse_agtype(records[0]['deleted']) if records else 0
    if not records or deleted == 0:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Service account {slug!r} not found',
        )


@service_accounts_router.post('/{slug}/organizations', status_code=204)
async def add_to_organization(
    slug: str,
    membership: dict[str, str],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:update')
        ),
    ],
) -> None:
    """Add a service account to an organization with a role."""
    org_slug = membership.get('organization_slug')
    role_slug = membership.get('role_slug')
    if not org_slug or not role_slug:
        raise fastapi.HTTPException(
            status_code=400,
            detail='organization_slug and role_slug are required',
        )

    query: typing.LiteralString = """
    MATCH (s:ServiceAccount {{slug: {slug}}})
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (r:Role {{slug: {role_slug}}})
    MERGE (s)-[m:MEMBER_OF]->(o)
    SET m.role = {role_slug}
    RETURN s, o, r
    """
    records = await db.execute(
        query,
        {
            'slug': slug,
            'org_slug': org_slug,
            'role_slug': role_slug,
        },
        ['s', 'o', 'r'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Service account {slug!r}, '
            f'organization {org_slug!r}, '
            f'or role {role_slug!r} not found',
        )
    await db.execute(_CLEAR_SHARED_OWNER_QUERY, {'slug': slug}, ['slug'])


@service_accounts_router.patch(
    '/{slug}/organizations/{org_slug}', status_code=204
)
async def update_organization_role(
    slug: str,
    org_slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:update')
        ),
    ],
) -> None:
    """Change a service account's role in an organization via JSON Patch.

    Parameters:
        slug (str): Service account slug.
        org_slug (str): Organization slug.
        operations (list): JSON Patch operations. Exactly one
            ``replace`` or ``add`` op targeting ``/role_slug``.

    Raises:
        fastapi.HTTPException: HTTP 400 on malformed patch, HTTP 404
            if membership or role not found.

    """
    role_slug = _helpers.extract_role_slug(operations)
    await _helpers.update_membership_role(
        db,
        principal_label='ServiceAccount',
        principal_match_prop='slug',
        principal_value=slug,
        org_slug=org_slug,
        role_slug=role_slug,
    )


@service_accounts_router.delete(
    '/{slug}/organizations/{org_slug}', status_code=204
)
async def remove_from_organization(
    slug: str,
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:update')
        ),
    ],
) -> None:
    """Remove a service account from an organization.

    When the organization owns the account (``org_id``), the removal
    also ends that ownership. Otherwise the former organization could
    still manage the account through its organization routes. The
    clear and the removal run in one transaction.
    """
    params = {'slug': slug, 'org_slug': org_slug}
    query: typing.LiteralString = """
    MATCH (s:ServiceAccount {{slug: {slug}}})
          -[m:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})
    DELETE m
    RETURN count(m) AS deleted
    """

    async def work(execute: graph.CypherExecute) -> None:
        await execute(_CLEAR_REMOVED_OWNER_QUERY, params, ['slug'])
        records = await execute(query, params, ['deleted'])
        deleted = graph.parse_agtype(records[0]['deleted']) if records else 0
        if not records or deleted == 0:
            # The exception rolls back the clear too.
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Service account {slug!r} is not a '
                f'member of organization {org_slug!r}',
            )

    await db.locked(f'service-account-membership:{slug}', work)


async def _require_org_role(
    db: graph.Graph, role_slug: str, auth: permissions.AuthContext
) -> None:
    """Refuse a role that an organization cannot give.

    A role with ``platform = true`` can grant platform permissions, and
    only setup gives the roles of the internal services. A caller can
    give only a role whose permissions they hold in the organization,
    so that a service account cannot get more access than its creator.

    Raises:
        403: The role grants a permission that the caller does not
            hold.
        404: No such role.
        422: The role is a platform role or an internal service role.

    """
    roles = await db.match(models.Role, {'slug': role_slug})
    if not roles:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Role {role_slug!r} not found'
        )
    if role_slug in seed.PLATFORM_ROLES or roles[0].platform:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'An organization cannot assign the role {role_slug!r}',
        )
    await _require_held_role(db, role_slug, auth)


async def _require_held_role(
    db: graph.Graph, role_slug: str, auth: permissions.AuthContext
) -> None:
    """Refuse when the role grants a permission that the caller does
    not hold. A platform operator holds all of them.

    Raises:
        403: The role grants a permission that the caller does not
            hold.

    """
    if auth.is_admin:
        return
    missing = sorted(
        name
        for name in await common_permissions.load_role_permissions(
            db, role_slug
        )
        if not common_permissions.holds(name, auth.permissions)
    )
    if missing:
        raise fastapi.HTTPException(
            status_code=403,
            detail=(
                f'The role {role_slug!r} grants permissions that you do not'
                f' hold: {", ".join(missing)}'
            ),
        )


async def require_manageable_service_account(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> None:
    """Refuse a change to a service account that is stronger than the
    caller.

    The caller must hold each permission of the current role of the
    account in the organization. Otherwise a key, a credential, or a
    changed account would let the caller act with more access than
    they have. Use it after :func:`member_org_id` narrowed the
    permissions to the organization.

    Raises:
        403: The role of the account grants a permission that the
            caller does not hold.

    """
    records = await db.execute(
        _MEMBER_ROLE_QUERY, {'slug': slug, 'org_slug': org_slug}, ['role']
    )
    role = graph.parse_agtype(records[0]['role']) if records else None
    if role:
        await _require_held_role(db, str(role), auth)


#: Route ``dependencies`` for a change to an account of the
#: organization (in addition to the ownership check of the router).
_MANAGE_SERVICE_ACCOUNT = [
    fastapi.Depends(require_manageable_service_account),
]


@org_service_accounts_router.post(
    '',
    response_model=models.ServiceAccountResponse,
    status_code=201,
)
async def create_org_service_account(
    org_slug: str,
    sa_create: models.OrgServiceAccountCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:manage')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Create a service account that the organization owns.

    Raises:
        404: No such role.
        409: The slug is in use.
        422: The role is a platform role or an internal service role.

    """
    await _require_org_role(db, sa_create.role_slug, auth)
    return await _create_service_account(
        db,
        models.ServiceAccountCreate(
            **sa_create.model_dump(), organization_slug=org_slug
        ),
    )


@org_service_accounts_router.get(
    '', response_model=list[models.ServiceAccountResponse]
)
async def list_org_service_accounts(
    org_id: org_auth.MemberOrgId,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:read')
        ),
    ],
    is_active: bool | None = None,
) -> list[models.ServiceAccountResponse]:
    """List the service accounts that the organization owns."""
    return await _list_accounts(db, {'org_id': org_id}, is_active)


@org_service_account_router.get(
    '', response_model=models.ServiceAccountResponse
)
async def get_org_service_account(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:read')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Get a service account that the organization owns."""
    return await get_service_account(slug, db, auth)


@org_service_account_router.patch(
    '',
    response_model=models.ServiceAccountResponse,
    dependencies=_MANAGE_SERVICE_ACCOUNT,
)
async def patch_org_service_account(
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:manage')
        ),
    ],
) -> models.ServiceAccountResponse:
    """Update a service account that the organization owns, with JSON
    Patch (RFC 6902)."""
    return await patch_service_account(slug, operations, db, auth)


@org_service_account_router.patch(
    '/role',
    status_code=204,
    dependencies=_MANAGE_SERVICE_ACCOUNT,
)
async def update_org_service_account_role(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:manage')
        ),
    ],
) -> None:
    """Change the role of the service account in the organization.

    The body is one ``replace`` operation on ``/role_slug``.

    Raises:
        400: The patch is not valid.
        404: No such role.
        422: The role is a platform role or an internal service role.

    """
    role_slug = _helpers.extract_role_slug(operations)
    await _require_org_role(db, role_slug, auth)
    await _helpers.update_membership_role(
        db,
        principal_label='ServiceAccount',
        principal_match_prop='slug',
        principal_value=slug,
        org_slug=org_slug,
        role_slug=role_slug,
    )


@org_service_account_router.delete(
    '',
    status_code=204,
    dependencies=_MANAGE_SERVICE_ACCOUNT,
    responses={
        409: {
            'description': (
                '``service_account_in_use``: a runner pool uses the '
                'service account as its credential. The ``detail`` '
                'object has ``error`` and ``message``.'
            ),
        },
    },
)
async def delete_org_service_account(
    slug: str,
    db: graph.Pool,
    runners: harness.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('service_account:manage')
        ),
    ],
) -> None:
    """Delete a service account that the organization owns, and its
    credentials."""
    await delete_service_account(slug, db, runners, auth)


# After its routes: include_router copies the routes that exist then.
org_service_accounts_router.include_router(org_service_account_router)


async def org_service_account_manager(
    request: fastapi.Request,
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> None:
    """Let ``service_account:manage`` use the key and credential routes.

    ``org_router`` mounts the routers of the global
    ``/service-accounts/{slug}/api-keys`` and ``client-credentials``
    routes, which check ``service_account:update``. That is a platform
    permission. In an organization, ``service_account:manage`` gives
    the same access to the accounts that the organization owns. Use
    this only on those mounts, after :func:`member_org_id` narrowed the
    permissions to the organization. A change also needs
    :func:`require_manageable_service_account`: a key or a credential
    acts with the role of the account.

    Raises:
        403: A change to an account whose role grants a permission that
            the caller does not hold.

    """
    if request.method in ('GET', 'HEAD'):
        return
    await require_manageable_service_account(org_slug, slug, db, auth)
    if common_permissions.holds('service_account:manage', auth.permissions):
        auth.permissions = auth.permissions | {'service_account:update'}
