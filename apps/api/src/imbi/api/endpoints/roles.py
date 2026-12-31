"""Role and permission management endpoints."""

import datetime
import functools
import logging
import typing

import fastapi
import pydantic

from imbi.api import models, realtime
from imbi.api.auth import permissions
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.relationships import relationship_link
from imbi.common import graph
from imbi.common import patch as json_patch
from imbi.common.graph import cypher as graph_cypher

LOGGER = logging.getLogger(__name__)

roles_router = fastapi.APIRouter(
    prefix='/roles',
    tags=['Roles'],
    dependencies=[fastapi.Depends(realtime.publishes_permissions)],
)


async def _read_role(
    execute: graph.CypherExecute, slug: str
) -> models.Role | None:
    """Read the role *slug* with *execute*, for example in the
    transaction of :meth:`graph.Graph.locked`."""
    stmt = graph_cypher.match(models.Role, {'slug': slug})
    records = await execute(stmt.cypher, stmt.params)
    if not records:
        return None
    return models.Role.model_validate(graph.parse_agtype(records[0]['n']))


async def _check_platform_edges(
    execute: graph.CypherExecute, role: models.Role
) -> None:
    """A role without ``platform`` cannot grant a platform permission or
    inherit from a platform role (422). ``load_principal_permissions``
    ignores such grants anyway; this keeps the stored data honest."""
    if role.platform:
        return
    for perm in role.permissions:
        if permissions.is_platform_permission(perm.name):
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'Permission {perm.name!r} is a platform'
                f' permission; role {role.slug!r} is not a platform role',
            )
    if role.parent_role is not None:
        parent = await _read_role(execute, role.parent_role.slug)
        if parent and parent.platform:
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'Role {role.slug!r} is not a platform role and'
                f' cannot inherit from platform role'
                f' {role.parent_role.slug!r}',
            )


async def _check_demotion(execute: graph.CypherExecute, slug: str) -> None:
    """A role cannot lose ``platform`` while it still has stored platform
    grants or a platform parent role (422). Otherwise the edges stay and
    take effect again when the role becomes a platform role again."""
    query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})'
        ' OPTIONAL MATCH (r)-[:GRANTS]->(p:Permission)'
        ' WITH r, collect(DISTINCT p.name) AS perms'
        ' OPTIONAL MATCH (r)-[:INHERITS_FROM]->(parent:Role)'
        ' WHERE parent.platform = true'
        ' RETURN perms, collect(DISTINCT parent.slug) AS parents'
    )
    records = await execute(query, {'slug': slug}, ['perms', 'parents'])
    if not records:
        return
    perms: list[str] = graph.parse_agtype(records[0].get('perms')) or []
    parents: list[str] = graph.parse_agtype(records[0].get('parents')) or []
    blocking = sorted(
        p for p in perms if permissions.is_platform_permission(p)
    ) + [f'parent role {p}' for p in parents]
    if blocking:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Role {slug!r} still has platform grants or a platform'
            f' parent role; remove them first: {", ".join(blocking)}',
        )


def _role_lock(slug: str) -> str:
    """The lock key of the role *slug*. The writes that check the
    ``platform`` state of a role hold it, so that they run one at a
    time per role."""
    return f'role:{slug}'


class _LockParent(Exception):
    """The patch sets the parent role *slug*, which the transaction does
    not lock: :func:`patch_role` retries with its lock."""

    def __init__(self, slug: str) -> None:
        super().__init__(slug)
        self.slug = slug


def _build_relationships(
    request: fastapi.Request,
    slug: str,
    permission_count: int = 0,
    user_count: int = 0,
) -> dict[str, models.RelationshipLink]:
    """Build relationships dict for a role."""
    return {
        'permissions': relationship_link(
            request.app.url_path_for('role_permissions', slug=slug),
            permission_count,
        ),
        'users': relationship_link(
            request.app.url_path_for('list_role_users', slug=slug),
            user_count,
        ),
    }


@roles_router.post('/', response_model=models.Role, status_code=201)
async def create_role(
    role: models.Role,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:create')),
    ],
) -> dict[str, typing.Any]:
    """Create a new role.

    Parameters:
        role: Role to create; its ``slug`` must be unique.

    Returns:
        The created role.

    Raises:
        403: ``platform`` is set and the caller is not a platform
            operator.
        409: If a role with the same slug already exists.
        422: A platform permission or a platform parent role on a role
            without ``platform``.

    """
    if role.platform:
        await permissions.require_platform_operator(auth)
    now = datetime.datetime.now(datetime.UTC)
    role.created_at = now
    role.updated_at = now

    async def work(execute: graph.CypherExecute) -> None:
        await _check_platform_edges(execute, role)
        with conflict_on_unique_violation(
            f'Role with slug {role.slug!r} already exists',
        ):
            for stmt in graph_cypher.create(role):
                await execute(stmt.cypher, stmt.params)

    # The parent role cannot become a platform role during the check.
    await db.locked(_role_lock((role.parent_role or role).slug), work)
    await db.embed_node(role)
    result = role.model_dump()
    result['relationships'] = _build_relationships(request, role.slug)
    return result


@roles_router.get('/')
async def list_roles(
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:read')),
    ],
) -> list[dict[str, typing.Any]]:
    """Retrieve all roles with relationship counts.

    Returns:
        Roles ordered by priority (descending) then name.

    """
    query: typing.LiteralString = (
        'MATCH (r:Role)'
        ' OPTIONAL MATCH (r)-[:GRANTS]->(p:Permission)'
        ' WITH r, count(DISTINCT p) AS permission_count'
        ' OPTIONAL MATCH (u:User)-[m:MEMBER_OF]->'
        '(o:Organization)'
        ' WHERE m.role = r.slug'
        ' WITH r, permission_count,'
        '      count(DISTINCT u) AS user_count'
        ' RETURN r, permission_count, user_count'
        ' ORDER BY r.priority DESC, r.name'
    )
    roles: list[dict[str, typing.Any]] = []
    records = await db.execute(
        query,
        columns=['r', 'permission_count', 'user_count'],
    )
    for record in records:
        role = graph.parse_agtype(record['r'])
        role['relationships'] = _build_relationships(
            request,
            role['slug'],
            graph.parse_agtype(record['permission_count']),
            graph.parse_agtype(record['user_count']),
        )
        roles.append(role)
    return roles


@roles_router.get('/{slug}')
async def get_role(
    slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:read')),
    ],
) -> dict[str, typing.Any]:
    """Retrieve a role by its slug with permissions and counts.

    Parameters:
        slug: The role's slug identifier.

    Returns:
        The role with permissions, parent_role, and
        relationships populated.

    Raises:
        404: If no role with the given slug exists.

    """
    results = await db.match(models.Role, {'slug': slug})
    role = results[0] if results else None
    if role is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role with slug {slug!r} not found',
        )

    # Load permissions via direct Cypher query
    perm_query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})-[:GRANTS]->'
        '(p:Permission)'
        ' RETURN p'
        ' ORDER BY p.name'
    )
    records = await db.execute(
        perm_query,
        {'slug': slug},
        columns=['p'],
    )
    role.permissions = [
        models.Permission(**graph.parse_agtype(r['p'])) for r in records
    ]

    permission_count = len(role.permissions)

    # Load parent role via direct Cypher query
    parent_query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})-[:INHERITS_FROM]->'
        '(parent:Role)'
        ' RETURN parent'
    )
    records = await db.execute(
        parent_query,
        {'slug': slug},
        columns=['parent'],
    )
    if records:
        role.parent_role = models.Role(
            **graph.parse_agtype(records[0]['parent'])
        )

    # Count users with this role
    user_count_query: typing.LiteralString = (
        'MATCH (u:User)-[m:MEMBER_OF]->(o:Organization)'
        ' WHERE m.role = {slug}'
        ' RETURN count(DISTINCT u) AS user_count'
    )
    records = await db.execute(
        user_count_query,
        {'slug': slug},
        columns=['user_count'],
    )
    user_count = graph.parse_agtype(records[0]['user_count']) if records else 0

    role_dict = role.model_dump()
    role_dict['relationships'] = _build_relationships(
        request,
        slug,
        permission_count,
        user_count,
    )
    return role_dict


@roles_router.get(
    '/{slug}/users',
    response_model=list[models.UserResponse],
    name='list_role_users',
)
async def list_role_users(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        # The principals of all organizations: platform operators only.
        fastapi.Depends(permissions.require_platform_operator),
    ],
) -> list[models.UserResponse]:
    """Retrieve all users assigned this role via org membership.

    Parameters:
        slug: Role slug identifier.

    Returns:
        Users with a MEMBER_OF relationship where the role
        property matches this role's slug.

    Raises:
        404: If role not found.

    """
    query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})'
        ' OPTIONAL MATCH (u:User)-[m:MEMBER_OF]->'
        '(o:Organization)'
        ' WHERE m.role = {slug}'
        ' RETURN r, collect(DISTINCT u) AS users'
    )
    records = await db.execute(
        query,
        {'slug': slug},
        columns=['r', 'users'],
    )
    if not records or not records[0].get('r'):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role with slug {slug!r} not found',
        )

    raw_users: typing.Any = graph.parse_agtype(records[0].get('users', '[]'))
    if isinstance(raw_users, str):
        raw_users = []
    return [models.UserResponse(**u) for u in raw_users if u]


@roles_router.get(
    '/{slug}/service-accounts',
    response_model=list[models.ServiceAccountResponse],
)
async def list_role_service_accounts(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        # The principals of all organizations: platform operators only.
        fastapi.Depends(permissions.require_platform_operator),
    ],
) -> list[models.ServiceAccountResponse]:
    """Retrieve service accounts assigned this role.

    Parameters:
        slug: Role slug identifier.

    Returns:
        Service accounts with a MEMBER_OF relationship where the
        role property matches this role's slug.

    Raises:
        404: If role not found.

    """
    query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})'
        ' OPTIONAL MATCH (s:ServiceAccount)-[m:MEMBER_OF]->'
        '(o:Organization)'
        ' WHERE m.role = {slug}'
        ' RETURN r, collect(DISTINCT s) AS service_accounts'
    )
    records = await db.execute(
        query,
        {'slug': slug},
        columns=['r', 'service_accounts'],
    )
    if not records or not records[0].get('r'):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role with slug {slug!r} not found',
        )

    raw_sa: typing.Any = graph.parse_agtype(
        records[0].get('service_accounts', '[]')
    )
    if isinstance(raw_sa, str):
        raw_sa = []
    return [models.ServiceAccountResponse(**sa) for sa in raw_sa if sa]


async def _patch_role(
    execute: graph.CypherExecute,
    slug: str,
    operations: list[json_patch.PatchOperation],
    auth: permissions.AuthContext,
    locked_parent: str | None,
) -> models.Role:
    """Read, check and write the role in the transaction of
    :func:`patch_role`. Return the written role.

    Raises:
        _LockParent: The patch sets a parent role other than
            *locked_parent*.

    """
    existing = await _read_role(execute, slug)
    if existing is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role with slug {slug!r} not found',
        )

    # System roles are editable, but the seed and memberships find them
    # by slug, so a system role keeps its slug and its system flag.
    readonly = json_patch.READONLY_PATHS | {'/is_system'}
    if existing.is_system:
        readonly |= {'/slug'}

    current = existing.model_dump(mode='json')
    current.pop('created_at', None)
    current.pop('updated_at', None)
    current.pop('permissions', None)
    current.pop('parent_role', None)

    patched = json_patch.apply_patch(current, operations, readonly)

    try:
        role = models.Role(**patched)
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    # The internal service accounts find their platform role by a slug
    # that is fixed in code, so a platform role keeps its slug.
    if role.slug != slug and (existing.platform or role.platform):
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Role {slug!r} is a platform role; its slug is fixed',
        )
    if role.parent_role is not None and role.parent_role.slug not in {
        slug,
        locked_parent,
    }:
        raise _LockParent(role.parent_role.slug)
    if role.platform != existing.platform:
        await permissions.require_platform_operator(auth)
    if existing.platform and not role.platform:
        await _check_demotion(execute, slug)
    await _check_platform_edges(execute, role)
    role.created_at = existing.created_at
    role.updated_at = datetime.datetime.now(datetime.UTC)
    if role.slug != slug:
        # Rename the node at the URL slug first, so the merge below
        # writes the node that the checks above examined. The unique
        # slug index refuses a rename onto an existing role (409).
        # MEMBER_OF edges (users and service accounts) store the role
        # slug, so the same write moves them to the new slug. Otherwise
        # the members lose the role, and a new role with the old slug
        # gets their memberships.
        rename_query: typing.LiteralString = (
            'MATCH (r:Role {{slug: {slug}}})'
            ' SET r.slug = {new_slug}'
            ' WITH r'
            ' OPTIONAL MATCH ()-[m:MEMBER_OF]->()'
            ' WHERE m.role = {slug}'
            ' SET m.role = {new_slug}'
            ' RETURN DISTINCT r.slug AS slug'
        )
        with conflict_on_unique_violation(
            f'Role with slug {role.slug!r} already exists',
        ):
            renamed = await execute(
                rename_query,
                {'slug': slug, 'new_slug': role.slug},
                ['slug'],
            )
        if not renamed:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Role with slug {slug!r} not found',
            )
    for stmt in graph_cypher.merge(role, ['slug']):
        await execute(stmt.cypher, stmt.params)
    return role


@roles_router.patch('/{slug}')
async def patch_role(
    slug: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:update')),
    ],
) -> dict[str, typing.Any]:
    """Partially update a role using JSON Patch (RFC 6902).

    Parameters:
        slug: Role slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated role with relationships.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        403: ``platform`` changes and the caller is not a platform
            operator.
        404: Role not found.
        409: The patch changes ``slug`` to the slug of another role.
        422: Patch test failed, the patch changes the ``slug`` of a
            platform role, or the role loses ``platform`` while it
            still has platform grants or a platform parent role.

    """
    # The lock is on the slug in the URL, also for a rename: the
    # concurrent requests address the role by that slug. A patch that
    # sets a parent role also locks the parent, so that it cannot become
    # a platform role during the check; the parent is known only after
    # the patch is applied, so the first try finds it.
    parent: str | None = None
    while True:
        try:
            role = await db.locked(
                [_role_lock(s) for s in (slug, parent) if s is not None],
                functools.partial(
                    _patch_role,
                    slug=slug,
                    operations=operations,
                    auth=auth,
                    locked_parent=parent,
                ),
            )
        except _LockParent as e:
            parent = e.slug
        else:
            break
    await db.embed_node(role)

    count_query: typing.LiteralString = (
        'MATCH (r:Role {{slug: {slug}}})'
        ' OPTIONAL MATCH (r)-[:GRANTS]->(p:Permission)'
        ' WITH r, count(DISTINCT p) AS permission_count'
        ' OPTIONAL MATCH (u:User)-[m:MEMBER_OF]->'
        '(o:Organization)'
        ' WHERE m.role = r.slug'
        ' RETURN count(DISTINCT u) AS user_count,'
        '        permission_count'
    )
    records = await db.execute(
        count_query,
        {'slug': role.slug},
        columns=['user_count', 'permission_count'],
    )
    permission_count = (
        graph.parse_agtype(records[0]['permission_count']) if records else 0
    )
    user_count = graph.parse_agtype(records[0]['user_count']) if records else 0

    result = role.model_dump()
    result['relationships'] = _build_relationships(
        request,
        role.slug,
        permission_count,
        user_count,
    )
    return result


@roles_router.delete('/{slug}', status_code=204)
async def delete_role(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:delete')),
    ],
) -> None:
    """Delete a role identified by its slug.

    System roles cannot be deleted.

    Parameters:
        slug: The slug identifier of the role to delete.

    Raises:
        400: If attempting to delete a system role.
        404: If no role with the given slug exists.

    """

    async def work(execute: graph.CypherExecute) -> None:
        role = await _read_role(execute, slug)
        if role is None:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Role with slug {slug!r} not found',
            )
        if role.is_system:
            raise fastapi.HTTPException(
                status_code=400,
                detail='Cannot delete system role',
            )
        query: typing.LiteralString = (
            'MATCH (n:Role {{slug: {slug}}}) DETACH DELETE n RETURN n'
        )
        await execute(query, {'slug': slug})

    # A PATCH, grant or create that checked the role cannot write
    # between this check and the delete, nor this delete between theirs.
    await db.locked(_role_lock(slug), work)


@roles_router.post(
    '/{slug}/permissions', status_code=204, name='role_permissions'
)
async def grant_permission(
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:update')),
    ],
    permission_name: str = fastapi.Body(..., embed=True),
) -> None:
    """Grant the named permission to the role.

    Parameters:
        slug: Role slug.
        permission_name: Permission name to grant.

    Raises:
        403: The permission is a platform permission and the caller is
            not a platform operator.
        404: If the role or the permission does not exist.
        422: If the permission is a platform permission and the role
            is not a platform role.

    """

    async def work(execute: graph.CypherExecute) -> None:
        role = await _read_role(execute, slug)
        if role is None:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Role with slug {slug!r} not found',
            )
        stmt = graph_cypher.match(models.Permission, {'name': permission_name})
        if not await execute(stmt.cypher, stmt.params):
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Permission {permission_name!r} not found',
            )
        if not role.platform and permissions.is_platform_permission(
            permission_name
        ):
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'Permission {permission_name!r} is a platform'
                f' permission; role {slug!r} is not a platform role',
            )
        if permissions.is_platform_permission(permission_name):
            await permissions.require_platform_operator(auth)

        query: typing.LiteralString = (
            'MATCH (role:Role {{slug: {slug}}})'
            ' MATCH (perm:Permission {{name: {permission_name}}})'
            ' MERGE (role)-[g:GRANTS]->(perm)'
            ' RETURN g'
        )
        await execute(
            query, {'slug': slug, 'permission_name': permission_name}
        )

    # A demotion of the role cannot run between the check and the grant.
    await db.locked(_role_lock(slug), work)

    LOGGER.info(
        'Granted permission %s to role %s',
        permission_name,
        slug,
    )


@roles_router.delete(
    '/{slug}/permissions/{permission_name}',
    status_code=204,
)
async def revoke_permission(
    slug: str,
    permission_name: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('role:update')),
    ],
) -> None:
    """Remove a granted permission from the specified role.

    Parameters:
        slug: Role slug identifying the role to modify.
        permission_name: Name of the permission to revoke.

    Raises:
        404: If the role does not exist or the permission is
            not granted to the role.

    """
    # Check if role exists
    results = await db.match(models.Role, {'slug': slug})
    role = results[0] if results else None
    if role is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role with slug {slug!r} not found',
        )

    # Delete GRANTS relationship
    query: typing.LiteralString = (
        'MATCH (role:Role {{slug: {slug}}})-[r:GRANTS]->'
        '(perm:Permission {{name: {permission_name}}})'
        ' DELETE r'
        ' RETURN count(r) AS deleted'
    )
    records = await db.execute(
        query,
        {'slug': slug, 'permission_name': permission_name},
        columns=['deleted'],
    )
    deleted_count = graph.parse_agtype(records[0]['deleted']) if records else 0
    if not deleted_count:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Permission {permission_name!r} not granted'
            f' to role {slug!r}',
        )

    LOGGER.info(
        'Revoked permission %s from role %s',
        permission_name,
        slug,
    )
