"""User management endpoints."""

import asyncio
import logging
import typing
from urllib import parse as urlparse

import fastapi
import psycopg
import pydantic

from imbi.api import memory, models, preferences, realtime
from imbi.api.auth import organizations as organizations_auth
from imbi.api.auth import password, permissions
from imbi.api.endpoints import _helpers
from imbi.api.identity import repository as identity_repository
from imbi.common import graph
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

users_router = fastapi.APIRouter(prefix='/users', tags=['Users'])
# A change of what a user can read.
_PUBLISHES = [fastapi.Depends(realtime.publishes_permissions)]


async def _load_user_memberships(
    db: graph.Graph, email: str
) -> list[dict[str, str]]:
    """Return the user's MEMBER_OF organizations as plain dicts."""
    query = """
    MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->(o:Organization)
    RETURN o.name, o.slug, COALESCE(m.role, 'readonly') AS role
    ORDER BY o.slug
    """
    records = await db.execute(
        query, {'email': email}, columns=['org_name', 'org_slug', 'role']
    )
    return [
        {
            'organization_name': graph.parse_agtype(r['org_name']),
            'organization_slug': graph.parse_agtype(r['org_slug']),
            'role': graph.parse_agtype(r['role']),
        }
        for r in records
    ]


async def _load_user_teams(
    db: graph.Graph, email: str
) -> list[dict[str, str]]:
    """Return the user's MEMBER_OF teams as plain dicts."""
    query = """
    MATCH (u:User {{email: {email}}})-[:MEMBER_OF]->(t:Team)
          -[:BELONGS_TO]->(o:Organization)
    RETURN t.name, t.slug, o.slug
    ORDER BY o.slug, t.slug
    """
    records = await db.execute(
        query,
        {'email': email},
        columns=['team_name', 'team_slug', 'org_slug'],
    )
    return [
        {
            'team_name': graph.parse_agtype(r['team_name']),
            'team_slug': graph.parse_agtype(r['team_slug']),
            'organization_slug': graph.parse_agtype(r['org_slug']),
        }
        for r in records
    ]


def _normalize_membership_input(
    value: typing.Any,
) -> list[dict[str, str]]:
    """Validate and normalize a patched ``organizations`` array.

    Each entry must be an object with ``organization_slug`` and ``role``
    string fields. Duplicates (same slug) are rejected.
    """
    if not isinstance(value, list):
        raise fastapi.HTTPException(
            status_code=400,
            detail="'organizations' must be an array",
        )
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    items: list[typing.Any] = value  # type: ignore[assignment]
    for entry in items:
        if not isinstance(entry, dict):
            raise fastapi.HTTPException(
                status_code=400,
                detail='Membership entries must be objects',
            )
        entry_dict: dict[str, typing.Any] = entry  # type: ignore[assignment]
        slug = entry_dict.get('organization_slug')
        role = entry_dict.get('role')
        if not isinstance(slug, str) or not slug:
            raise fastapi.HTTPException(
                status_code=400,
                detail="Membership 'organization_slug' is required",
            )
        if not isinstance(role, str) or not role:
            raise fastapi.HTTPException(
                status_code=400,
                detail="Membership 'role' is required",
            )
        if slug in seen:
            raise fastapi.HTTPException(
                status_code=400,
                detail=f'Duplicate membership for organization {slug!r}',
            )
        seen.add(slug)
        normalized.append({'organization_slug': slug, 'role': role})
    return normalized


async def _reconcile_user_memberships(
    db: graph.Graph,
    email: str,
    existing: list[dict[str, str]],
    desired: list[dict[str, str]],
) -> None:
    """Apply MEMBER_OF edge add/remove/update to match ``desired``.

    Validates that every desired org_slug and role_slug exists before
    making any edge mutations.
    """
    desired_by_slug = {m['organization_slug']: m['role'] for m in desired}
    existing_by_slug = {m['organization_slug']: m['role'] for m in existing}

    org_slugs = sorted(set(desired_by_slug) | set(existing_by_slug))
    role_slugs = sorted({m['role'] for m in desired})

    if desired_by_slug:
        validation = await db.execute(
            'MATCH (o:Organization) WHERE o.slug IN {slugs}'
            ' RETURN collect(o.slug) AS found',
            {'slugs': list(desired_by_slug)},
            columns=['found'],
        )
        found_orgs: list[str] = (
            graph.parse_agtype(validation[0]['found']) if validation else []
        )
        missing = set(desired_by_slug) - set(found_orgs or [])
        if missing:
            raise fastapi.HTTPException(
                status_code=400,
                detail=f'Unknown organization(s): {sorted(missing)}',
            )

    if role_slugs:
        validation = await db.execute(
            'MATCH (r:Role) WHERE r.slug IN {slugs}'
            ' RETURN collect(r.slug) AS found',
            {'slugs': role_slugs},
            columns=['found'],
        )
        found_roles: list[str] = (
            graph.parse_agtype(validation[0]['found']) if validation else []
        )
        missing_roles = set(role_slugs) - set(found_roles or [])
        if missing_roles:
            raise fastapi.HTTPException(
                status_code=400,
                detail=f'Unknown role(s): {sorted(missing_roles)}',
            )

    for slug in org_slugs:
        if slug in desired_by_slug and slug not in existing_by_slug:
            await db.execute(
                'MATCH (u:User {{email: {email}}}),'
                ' (o:Organization {{slug: {org_slug}}})'
                ' CREATE (u)-[:MEMBER_OF {{role: {role}}}]->(o)',
                {
                    'email': email,
                    'org_slug': slug,
                    'role': desired_by_slug[slug],
                },
            )
        elif slug in desired_by_slug and slug in existing_by_slug:
            if desired_by_slug[slug] != existing_by_slug[slug]:
                await db.execute(
                    'MATCH (:User {{email: {email}}})'
                    '-[m:MEMBER_OF]->'
                    '(:Organization {{slug: {org_slug}}})'
                    ' SET m.role = {role}'
                    ' RETURN m',
                    {
                        'email': email,
                        'org_slug': slug,
                        'role': desired_by_slug[slug],
                    },
                    columns=['m'],
                )
        else:
            await db.execute(
                'MATCH (:User {{email: {email}}})'
                '-[m:MEMBER_OF]->'
                '(:Organization {{slug: {org_slug}}})'
                ' DELETE m',
                {'email': email, 'org_slug': slug},
            )


@users_router.post('/', response_model=models.UserResponse, status_code=201)
async def create_user(
    user_create: models.UserCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:create')),
    ],
) -> models.UserResponse:
    """Create a new user account.

    Parameters:
        user_create (models.UserCreate): User creation data including
            optional password. If password is None, creates an OAuth-only
            user.

    Returns:
        models.UserResponse: The created user (without password_hash).

    Raises:
        fastapi.HTTPException: HTTP 409 if email already exists.

    """
    # Hash password if provided
    password_hash = None
    if user_create.password:
        password_hash = await asyncio.to_thread(
            password.hash_password, user_create.password
        )

    # Prevent non-admins from creating admin users
    if user_create.is_admin and not auth.require_user.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only admins can create admin users',
        )

    # Prevent service accounts from having passwords
    if user_create.is_service_account and user_create.password:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Service accounts cannot have passwords',
        )

    # Prevent service accounts from being admins
    if user_create.is_service_account and user_create.is_admin:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Service accounts cannot be admins',
        )

    # Create user model
    user = models.User(
        email=user_create.email,
        display_name=user_create.display_name,
        password_hash=password_hash,
        is_active=user_create.is_active,
        is_admin=user_create.is_admin,
        is_service_account=user_create.is_service_account,
        email_notifications=user_create.email_notifications,
    )

    # Check if user already exists before creating to avoid
    # silent upsert (merge would overwrite a pre-existing user)
    existing = await db.match(
        models.User,
        {'email': user.email},
    )
    if existing:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(f'User with email {user.email!r} already exists'),
        )

    with _helpers.conflict_on_unique_violation(
        f'User with email {user.email!r} already exists',
    ):
        await db.create(user)

    # Create MEMBER_OF relationship to organization with role
    membership_query = """
    MATCH (u:User {{email: {email}}}),
          (o:Organization {{slug: {org_slug}}}),
          (r:Role {{slug: {role_slug}}})
    MERGE (u)-[m:MEMBER_OF]->(o)
    SET m.role = {role_slug}
    RETURN o.name, o.slug, r.slug
    """
    records = await db.execute(
        membership_query,
        {
            'email': user.email,
            'org_slug': user_create.organization_slug,
            'role_slug': user_create.role_slug,
        },
        columns=['org_name', 'org_slug', 'role'],
    )

    organizations: list[models.OrgMembership] = []
    if not records:
        # Rollback: delete the user node
        await db.delete(user)
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Organization {user_create.organization_slug!r}'
                f' or role {user_create.role_slug!r} not found'
            ),
        )
    for record in records:
        organizations.append(
            models.OrgMembership(
                organization_name=graph.parse_agtype(
                    record['org_name'],
                ),
                organization_slug=graph.parse_agtype(
                    record['org_slug'],
                ),
                role=graph.parse_agtype(record['role']),
            )
        )

    # Return response model without password hash
    return models.UserResponse(
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        is_service_account=user.is_service_account,
        created_at=user.created_at,
        last_login=user.last_login,
        avatar_url=user.avatar_url,
        email_notifications=user.email_notifications,
        organizations=organizations,
    )


#: The users who are members of one of the organizations ``slugs``.
_SHARED_ORG_USERS_QUERY: typing.LiteralString = """
MATCH (u:User)-[:MEMBER_OF]->(o:Organization)
WHERE o.id IN {org_ids}
  AND ({is_active} IS NULL OR u.is_active = {is_active})
  AND ({is_admin} IS NULL OR u.is_admin = {is_admin})
RETURN DISTINCT u
"""


@users_router.get('/', response_model=list[models.UserResponse])
async def list_users(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:read')),
    ],
    is_active: bool | None = None,
    is_admin: bool | None = None,
) -> list[models.UserResponse]:
    """Retrieve users with optional filtering.

    A platform operator (``is_admin``) gets all users. Any other caller
    gets only the users who share an organization with them.

    Parameters:
        is_active (bool | None): If provided, filter by active status.
        is_admin (bool | None): If provided, filter by admin status.

    Returns:
        list[models.UserResponse]: Users ordered by email, without
            password hashes.

    """
    parameters: dict[str, typing.Any] = {}
    if is_active is not None:
        parameters['is_active'] = is_active
    if is_admin is not None:
        parameters['is_admin'] = is_admin

    if auth.is_admin:
        nodes = await db.match(
            models.User,
            parameters if parameters else None,
            order_by='email',
        )
    else:
        records = await db.execute(
            _SHARED_ORG_USERS_QUERY,
            {
                'org_ids': list(
                    (await permissions.member_organizations(db, auth)).values()
                ),
                'is_active': is_active,
                'is_admin': is_admin,
            },
            ['u'],
        )
        nodes = sorted(
            (
                models.User.model_validate(graph.parse_agtype(r['u']))
                for r in records
            ),
            key=lambda user: user.email,
        )

    users: list[models.UserResponse] = []
    for user in nodes:
        users.append(
            models.UserResponse(
                email=user.email,
                display_name=user.display_name,
                is_active=user.is_active,
                is_admin=user.is_admin,
                is_service_account=user.is_service_account,
                created_at=user.created_at,
                last_login=user.last_login,
                avatar_url=user.avatar_url,
                email_notifications=user.email_notifications,
            )
        )
    return users


@users_router.get('/by-identity', response_model=models.UserResponse)
async def get_user_by_identity(
    integration_slug: str,
    subject: str,
    org_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:read')),
    ],
) -> models.UserResponse:
    """Look up a user by an external identity subject on an Integration.

    Used by inbound webhook gateways to attribute external events
    (e.g. a GitHub deployment) to the corresponding Imbi user.
    Integration slugs are unique only in each organization, so only the
    Integration of ``org_id`` and the org-less Integrations (login
    providers and other Integrations with no organization) match. When
    the Integration of ``org_id`` has the slug, only its connections
    match. Returns 404 when no active ``IdentityConnection`` matches.
    """
    user_id = await identity_repository.find_user_by_integration_slug(
        db, integration_slug, subject, org_id
    )
    if user_id is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'No user matches integration {integration_slug!r} '
                f'subject {subject!r}'
            ),
        )

    results = await db.match(models.User, {'id': user_id})
    if not results:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with id {user_id!r} not found',
        )
    user = results[0]

    org_records = await _load_user_memberships(db, user.email)
    organizations = [
        models.OrgMembership(
            organization_name=record['organization_name'],
            organization_slug=record['organization_slug'],
            role=record['role'],
        )
        for record in org_records
    ]

    return models.UserResponse(
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        is_service_account=user.is_service_account,
        created_at=user.created_at,
        last_login=user.last_login,
        avatar_url=user.avatar_url,
        email_notifications=user.email_notifications,
        organizations=organizations,
    )


class CallerPermissions(pydantic.BaseModel):
    is_admin: bool
    permissions: list[str]


@users_router.get('/me/permissions', response_model=CallerPermissions)
async def get_current_permissions(
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> CallerPermissions:
    """Return the caller's effective permissions.

    Unlike ``GET /users/me``, this works for every principal, service
    accounts included: imbi-mcp lists an agent's tools with it (harness
    plan P7).
    """
    return CallerPermissions(
        is_admin=auth.is_admin, permissions=sorted(auth.permissions)
    )


@users_router.get('/me', response_model=models.CurrentUserResponse)
async def get_current_user_profile(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> models.CurrentUserResponse:
    """Return the authenticated user's own profile and permissions.

    Unlike ``GET /users/{email}``, this includes the caller's effective
    permission set so the UI can gate features without a second request.
    Requires a human user; service-account tokens receive HTTP 403.

    Returns:
        models.CurrentUserResponse: The caller's profile with loaded
            organization memberships and effective permissions.

    """
    user = auth.require_user

    memberships = await _load_user_memberships(db, user.email)
    organizations = [
        models.CurrentUserOrgMembership(
            **m,
            permissions=sorted(
                await organizations_auth.org_permissions(
                    db, auth, m['organization_slug']
                )
            ),
        )
        for m in memberships
    ]
    team_records = await _load_user_teams(db, user.email)
    teams = [models.TeamMembership(**t) for t in team_records]

    return models.CurrentUserResponse(
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        is_service_account=user.is_service_account,
        created_at=user.created_at,
        last_login=user.last_login,
        avatar_url=user.avatar_url,
        email_notifications=user.email_notifications,
        organizations=organizations,
        permissions=sorted(auth.permissions),
        teams=teams,
    )


@users_router.patch('/me', status_code=204)
async def patch_current_user(
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> None:
    """Change the authenticated user's own display name via JSON Patch.

    Only ``/display_name`` can change here. The other fields need
    ``PATCH /users/{email}`` and the ``user:update`` permission.
    Requires a human user; service-account tokens receive HTTP 403.

    Raises:
        fastapi.HTTPException: HTTP 400 if the patch touches another
            path or leaves the display name empty.

    """
    user = auth.require_user
    error = fastapi.HTTPException(
        status_code=400,
        detail='Only /display_name can change, to a non-empty string',
    )
    # Check each operation, not only the result: an add then a remove
    # of another path leaves a result that looks valid.
    if any(
        path not in (None, '/display_name')
        for op in operations
        for path in (op.path, op.from_)
    ):
        raise error
    patched = json_patch.apply_patch(
        {'display_name': user.display_name}, operations
    )
    display_name = patched.get('display_name')
    if not isinstance(display_name, str) or not display_name.strip():
        raise error
    await db.execute(
        'MATCH (u:User {{email: {email}}}) SET u.display_name = {name}',
        {'email': user.email, 'name': display_name.strip()},
    )


@users_router.get(
    '/me/preferences/{namespace}',
    response_model=preferences.PreferencesResponse,
)
async def get_current_user_preferences(
    namespace: preferences.Namespace,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> preferences.PreferencesResponse:
    """Return the caller's stored preferences in ``namespace``.

    The value has the shape of the namespace's model, with the
    defaults of the fields that are not stored (in ``slack_home`` the
    section ``order`` holds every key). Requires a human user;
    service-account tokens receive HTTP 403.

    Raises:
        fastapi.HTTPException: HTTP 404 when no preferences are
            stored. The caller then uses the defaults.

    """
    email = auth.require_user.email

    async def read(
        _execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> dict[str, typing.Any] | None:
        return await preferences.get(conn, email, namespace)

    row = await db.locked_with_connection(preferences.lock_key(email), read)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail='No preferences are stored'
        )
    # A stored value gets the defaults of fields added since.
    row['value'] = preferences.normalize(namespace, row['value'])
    return preferences.PreferencesResponse.model_validate(row)


@users_router.put(
    '/me/preferences/{namespace}',
    response_model=preferences.PreferencesResponse,
)
async def put_current_user_preferences(
    namespace: preferences.Namespace,
    body: preferences.PreferencesWrite,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> preferences.PreferencesResponse:
    """Replace the caller's preferences in ``namespace``.

    ``version`` must be the stored version, or 0 when no preferences
    are stored. Each write adds 1 to the version. This is personal UI
    state, so no operations log entry is written. Requires a human
    user; service-account tokens receive HTTP 403.

    Raises:
        fastapi.HTTPException: HTTP 409 when ``version`` is not the
            stored version. Read again and apply the change again.
        fastapi.HTTPException: HTTP 404 when the user was deleted
            before the first write.
        fastapi.HTTPException: HTTP 422 when ``value`` is not valid
            for ``namespace``.

    """
    email = auth.require_user.email
    try:
        value = preferences.normalize(namespace, body.value)
    except pydantic.ValidationError as error:
        raise fastapi.HTTPException(
            status_code=422,
            detail=error.errors(include_url=False, include_context=False),
        ) from error

    async def write(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> dict[str, typing.Any] | None:
        # A delete of the user can finish between the auth check and
        # this lock. Do not insert a row for a user that is gone.
        if body.version == 0 and not await execute(
            'MATCH (n:User {{email: {email}}}) RETURN n', {'email': email}
        ):
            raise fastapi.HTTPException(
                status_code=404, detail='User not found'
            )
        return await preferences.put(
            conn, email, namespace, value, body.version
        )

    row = await db.locked_with_connection(preferences.lock_key(email), write)
    if row is None:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Version {body.version} is not the stored version',
        )
    return preferences.PreferencesResponse.model_validate(row)


@users_router.get('/{email}', response_model=models.UserResponse)
async def get_user(
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:read')),
    ],
) -> models.UserResponse:
    """Retrieve a user by email with loaded organization memberships.

    Parameters:
        email (str): Email address of the user to retrieve.

    Returns:
        models.UserResponse: User with loaded organizations, without
            password hash.

    Raises:
        fastapi.HTTPException: HTTP 404 if user not found.

    """
    # URL decode email in case it's percent-encoded
    email = urlparse.unquote(email)

    results = await db.match(models.User, {'email': email})
    if not results:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with email {email!r} not found',
        )
    user = results[0]

    # Load organization memberships via Cypher
    org_query = """
    MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->(o:Organization)
    RETURN o.name, o.slug, COALESCE(m.role, 'readonly') AS role
    ORDER BY o.name
    """
    org_records = await db.execute(
        org_query,
        {'email': email},
        columns=['org_name', 'org_slug', 'role'],
    )

    organizations: list[models.OrgMembership] = []
    for record in org_records:
        organizations.append(
            models.OrgMembership(
                organization_name=graph.parse_agtype(
                    record['org_name'],
                ),
                organization_slug=graph.parse_agtype(
                    record['org_slug'],
                ),
                role=graph.parse_agtype(record['role']),
            )
        )

    return models.UserResponse(
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        is_service_account=user.is_service_account,
        created_at=user.created_at,
        last_login=user.last_login,
        avatar_url=user.avatar_url,
        email_notifications=user.email_notifications,
        organizations=organizations,
    )


_PATCHABLE_USER_FIELDS: tuple[typing.LiteralString, ...] = (
    'display_name',
    'is_active',
    'is_admin',
    'is_service_account',
    'email_notifications',
)


@users_router.patch(
    '/{email}',
    dependencies=_PUBLISHES,
    response_model=models.UserResponse,
    responses={
        409: {
            'model': _helpers.ErrorDetail,
            'description': (
                'An admin grant met a user that became a service account '
                'after the read.'
            ),
        },
    },
)
async def patch_user(
    email: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:update')),
    ],
) -> models.UserResponse:
    """Partially update a user using JSON Patch (RFC 6902).

    Parameters:
        email: Email from URL path (percent-encoded).
        operations: JSON Patch operations.

    Returns:
        The updated user.

    Raises:
        fastapi.HTTPException: HTTP 400 if invalid patch, read-only
            path, or business logic violation. HTTP 403 if insufficient
            privileges. HTTP 404 if user not found. HTTP 409 if an
            admin grant meets a user that became a service account.
            HTTP 422 if patch test failed.

    """
    email = urlparse.unquote(email)

    results = await db.match(models.User, {'email': email})
    if not results:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with email {email!r} not found',
        )
    existing_user = results[0]

    # Prevent non-admins from modifying admin users
    if existing_user.is_admin and not auth.require_user.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only admins can modify admin users',
        )

    # Load current memberships for inclusion in the patchable document
    existing_orgs = await _load_user_memberships(db, email)

    # Build patchable document (exclude password_hash and timestamps)
    current: dict[str, typing.Any] = {
        'email': existing_user.email,
        'display_name': existing_user.display_name,
        'is_active': existing_user.is_active,
        'is_admin': existing_user.is_admin,
        'is_service_account': existing_user.is_service_account,
        'email_notifications': existing_user.email_notifications,
        'organizations': [
            {
                'organization_slug': m['organization_slug'],
                'role': m['role'],
            }
            for m in existing_orgs
        ],
    }

    patched = json_patch.apply_patch(
        current,
        operations,
        readonly_paths=json_patch.READONLY_PATHS | frozenset(['/email']),
    )

    # Prevent non-admins from granting admin privileges
    if patched.get('is_admin') and not auth.require_user.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only admins can grant admin privileges',
        )

    # Prevent users from deactivating themselves
    if email == auth.require_user.email and not patched.get('is_active', True):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Cannot deactivate your own account',
        )

    # Prevent service accounts from being admins
    if patched.get('is_service_account') and patched.get('is_admin'):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Service accounts cannot be admins',
        )

    updated_user = models.User(
        email=patched['email'],
        display_name=patched.get('display_name', existing_user.display_name),
        is_active=patched.get('is_active', existing_user.is_active),
        is_admin=patched.get('is_admin', existing_user.is_admin),
        is_service_account=patched.get(
            'is_service_account', existing_user.is_service_account
        ),
        email_notifications=patched.get(
            'email_notifications', existing_user.email_notifications
        ),
        created_at=existing_user.created_at,
        last_login=existing_user.last_login,
        avatar_url=existing_user.avatar_url,
    )

    # Normalize and validate memberships before persisting user changes
    new_orgs_raw = patched.get('organizations', [])
    new_orgs = _normalize_membership_input(new_orgs_raw)
    memberships_changed = {
        (o['organization_slug'], o['role']) for o in new_orgs
    } != {(o['organization_slug'], o['role']) for o in existing_orgs}

    # Set only the fields that this patch changes. A write of the full
    # user, or of fields that the patch did not change, would put back
    # values read above and undo a change made since, for example a
    # deactivation by another admin (SEC-2). A service account has no
    # password, so its hash is removed.
    changes: dict[typing.LiteralString, typing.Any] = {
        field: getattr(updated_user, field)
        for field in _PATCHABLE_USER_FIELDS
        if getattr(updated_user, field) != getattr(existing_user, field)
    }
    assignments: list[typing.LiteralString] = [
        f'u.{field} = {{{field}}}' for field in changes
    ]
    if changes.get('is_service_account'):
        assignments.append('u.password_hash = null')
        # The admin check above used the read; a grant made since then
        # must not stay on a service account.
        if 'is_admin' not in changes:
            assignments.append('u.is_admin = false')
    # A grant of admin must not go on a user that became a service
    # account after the read.
    guard: typing.LiteralString = (
        'WHERE NOT coalesce(u.is_service_account, false) '
        if changes.get('is_admin') and 'is_service_account' not in changes
        else ''
    )
    if assignments:
        rows = await db.execute(
            'MATCH (u:User {{email: {email}}}) '
            + guard
            + 'SET '
            + ', '.join(assignments)
            + ' RETURN u.email AS email',
            {'email': email, **changes},
            columns=['email'],
        )
        if guard and not rows:
            raise fastapi.HTTPException(
                status_code=409,
                detail='Service accounts cannot be admins',
            )

    # Reconcile organization memberships if the patch changed them
    if memberships_changed:
        await _reconcile_user_memberships(db, email, existing_orgs, new_orgs)

    # Return the stored user, not the values read before the write: a
    # change made since the read to a field this patch did not set
    # stays, and the response must show it.
    stored = await db.match(models.User, {'email': email})
    if not stored:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with email {email!r} not found',
        )
    stored_user = stored[0]
    final_orgs = await _load_user_memberships(db, email)
    return models.UserResponse(
        email=stored_user.email,
        display_name=stored_user.display_name,
        is_active=stored_user.is_active,
        is_admin=stored_user.is_admin,
        is_service_account=stored_user.is_service_account,
        created_at=stored_user.created_at,
        last_login=stored_user.last_login,
        avatar_url=stored_user.avatar_url,
        email_notifications=stored_user.email_notifications,
        organizations=[
            models.OrgMembership(
                organization_name=m['organization_name'],
                organization_slug=m['organization_slug'],
                role=m['role'],
            )
            for m in final_orgs
        ],
    )


@users_router.delete('/{email}', status_code=204, dependencies=_PUBLISHES)
async def delete_user(
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:delete')),
    ],
) -> None:
    """Delete a user account.

    Parameters:
        email (str): Email of user to delete.

    Raises:
        fastapi.HTTPException: HTTP 400 if trying to delete yourself,
            or HTTP 404 if user not found.

    """
    # URL decode email in case it's percent-encoded
    email = urlparse.unquote(email)

    # Prevent self-deletion
    if email == auth.require_user.email:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Cannot delete your own account',
        )

    async def delete(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> None:
        records = await execute(
            'MATCH (n:User {{email: {email}}}) DETACH DELETE n RETURN n',
            {'email': email},
        )
        if not records:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'User with email {email!r} not found',
            )
        await preferences.delete_user(conn, email)
        await memory.purge(conn, None, f'people/{email}/')
        # Stars are keyed by email: a new account with the same email
        # must not get the stars of the deleted account.
        await conn.execute(
            'DELETE FROM workflows.workflow_stars WHERE email = %s',
            (email,),
        )

    await db.locked_with_connection(preferences.lock_key(email), delete)


@users_router.post(
    '/{email}/password',
    status_code=204,
    responses={
        409: {
            'model': _helpers.ErrorDetail,
            'description': (
                'The password changed after the current password was '
                'checked, or the user became a service account.'
            ),
        },
    },
)
async def change_password(
    email: str,
    password_change: models.PasswordChangeRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> None:
    """Change a user's password.

    Parameters:
        email (str): Email of user whose password to change.
        password_change (models.PasswordChangeRequest): Password change
            data with current and new passwords.

    Raises:
        fastapi.HTTPException: HTTP 401 if current password is wrong
            (non-admin), HTTP 403 if not self or admin, or if a
            non-admin targets an admin, HTTP 404 if user not found, or
            HTTP 409 if the password changed after the current password
            was checked or the user became a service account.

    """
    # URL decode email in case it's percent-encoded
    email = urlparse.unquote(email)

    # Check permission: must be self or have user:update permission
    is_self = email == auth.require_user.email
    has_permission = (
        'user:update' in auth.permissions or auth.require_user.is_admin
    )

    if not is_self and not has_permission:
        raise fastapi.HTTPException(
            status_code=403,
            detail="Cannot change another user's password",
        )

    # Fetch user
    results = await db.match(models.User, {'email': email})
    if not results:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with email {email!r} not found',
        )
    user = results[0]

    # Only a platform admin may set a platform admin's password; anyone
    # else with user:update could otherwise take over an admin account.
    if not is_self and user.is_admin and not auth.require_user.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only admins can change an admin password',
        )

    # Prevent password changes for service accounts
    if user.is_service_account:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Service accounts cannot have passwords',
        )

    # Verify current password if user is changing their own password
    if is_self:
        if not password_change.current_password:
            raise fastapi.HTTPException(
                status_code=400,
                detail='Current password is required',
            )
        if not user.password_hash or not await asyncio.to_thread(
            password.verify_password,
            password_change.current_password,
            user.password_hash,
        ):
            raise fastapi.HTTPException(
                status_code=401,
                detail='Current password is incorrect',
            )

    # Set only the hash: a write of the full user would undo a
    # deactivation or role change made since the read above (SEC-2).
    new_hash = await asyncio.to_thread(
        password.hash_password, password_change.new_password
    )
    if not is_self:
        # A user made a service account since the read must not get
        # a password. A user made an admin since the read keeps the
        # admin check above.
        caller_is_admin = auth.require_user.is_admin
        if not await db.execute(
            'MATCH (u:User {{email: {email}}}) '
            'WHERE NOT coalesce(u.is_service_account, false) '
            'AND ({caller_is_admin} OR NOT coalesce(u.is_admin, false)) '
            'SET u.password_hash = {hash} RETURN u.email AS email',
            {
                'email': email,
                'hash': new_hash,
                'caller_is_admin': caller_is_admin,
            },
            columns=['email'],
        ):
            current = await db.match(models.User, {'email': email})
            if current and current[0].is_admin and not caller_is_admin:
                raise fastapi.HTTPException(
                    status_code=403,
                    detail='Only admins can change an admin password',
                )
            raise fastapi.HTTPException(
                status_code=409, detail='User became a service account'
            )
        return
    # A self-service change replaces only the hash that it checked: a
    # reset made since the check, for example by an admin after a
    # compromise, must stay.
    if not await db.execute(
        'MATCH (u:User {{email: {email}}}) '
        'WHERE u.password_hash = {old} '
        'SET u.password_hash = {hash} RETURN u.email AS email',
        {'email': email, 'old': user.password_hash, 'hash': new_hash},
        columns=['email'],
    ):
        raise fastapi.HTTPException(
            status_code=409, detail='Password changed concurrently'
        )


@users_router.delete('/{email}/mfa', status_code=204)
async def reset_user_mfa(
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:update')),
    ],
) -> None:
    """Remove a user's MFA so a locked-out user can sign in again.

    Deletes the TOTP secret and backup codes. The user signs in with
    the password only and can enroll again from Settings > Security.
    Gated by ``user:update``, the permission that also lets an admin
    reset another user's password.

    Raises:
        fastapi.HTTPException: HTTP 400 for the caller's own account
            (use ``DELETE /mfa/disable``, which needs the password or a
            code), HTTP 403 if a non-admin targets an admin, or HTTP 404
            if user not found.

    """
    email = urlparse.unquote(email)
    if email == auth.require_user.email:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Use DELETE /mfa/disable to turn off your own MFA',
        )
    results = await db.match(models.User, {'email': email})
    if not results:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User with email {email!r} not found',
        )
    if results[0].is_admin and not auth.require_user.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only admins can reset MFA for admin users',
        )
    query: typing.LiteralString = """
    MATCH (u:User {{email: {email}}})
          <-[:MFA_FOR]-(t:TOTPSecret)
    DETACH DELETE t
    """
    await db.execute(query, {'email': email})
    LOGGER.info('MFA reset for user %s by %s', email, auth.principal_name)


@users_router.post(
    '/{email}/organizations', status_code=204, dependencies=_PUBLISHES
)
async def add_to_organization(
    email: str,
    membership: dict[str, str],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:update')),
    ],
) -> None:
    """Add a user to an organization with a role.

    Parameters:
        email (str): Email of user to add.
        membership (dict): Dictionary with 'organization_slug' and
            'role_slug' keys.

    Raises:
        fastapi.HTTPException: HTTP 400 if required fields missing,
            HTTP 404 if user, organization, or role not found.

    """
    email = urlparse.unquote(email)

    org_slug = membership.get('organization_slug')
    role_slug = membership.get('role_slug')
    if not org_slug or not role_slug:
        raise fastapi.HTTPException(
            status_code=400,
            detail='organization_slug and role_slug are required',
        )

    query = """
    MATCH (u:User {{email: {email}}}),
          (o:Organization {{slug: {org_slug}}}),
          (r:Role {{slug: {role_slug}}})
    RETURN u, o, r
    """
    records = await db.execute(
        query,
        {
            'email': email,
            'org_slug': org_slug,
            'role_slug': role_slug,
        },
        columns=['u', 'o', 'r'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User {email!r}, organization {org_slug!r},'
            f' or role {role_slug!r} not found',
        )
    await _helpers.set_user_membership(db, email, org_slug, role_slug)


@users_router.patch(
    '/{email}/organizations/{org_slug}',
    dependencies=_PUBLISHES,
    status_code=204,
)
async def update_organization_role(
    email: str,
    org_slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:update')),
    ],
) -> None:
    """Change a user's role in an organization via JSON Patch.

    Parameters:
        email (str): Email of user.
        org_slug (str): Organization slug.
        operations (list): JSON Patch operations. Exactly one
            ``replace`` or ``add`` op targeting ``/role_slug``.

    Raises:
        fastapi.HTTPException: HTTP 400 on malformed patch, HTTP 404
            if membership or role not found.

    """
    email = urlparse.unquote(email)
    role_slug = _helpers.extract_role_slug(operations)
    await _helpers.update_membership_role(
        db,
        principal_label='User',
        principal_match_prop='email',
        principal_value=email,
        org_slug=org_slug,
        role_slug=role_slug,
    )


@users_router.delete(
    '/{email}/organizations/{org_slug}',
    dependencies=_PUBLISHES,
    status_code=204,
)
async def remove_from_organization(
    email: str,
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('user:update')),
    ],
) -> None:
    """Remove a user from an organization.

    Parameters:
        email (str): Email of user.
        org_slug (str): Organization slug.

    Raises:
        fastapi.HTTPException: HTTP 404 if membership not found.

    """
    email = urlparse.unquote(email)
    if not await _helpers.remove_user_membership(db, email, org_slug):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User {email!r} is not a member of '
            f'organization {org_slug!r}',
        )
