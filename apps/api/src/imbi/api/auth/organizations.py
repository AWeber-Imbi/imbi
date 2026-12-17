"""Membership of the organization in the request path.

Most permissions are not scoped to an organization. Most routers
mounted at ``/organizations/{org_slug}/...`` are in ``org_router``
(:mod:`imbi.api.endpoints.organizations`), which has
:func:`member_org_id` as a router dependency, so that a caller can
only use the routes of an organization that they are a member of
(``MEMBER_OF``). Some mounts are outside it and add their own check:
the document presence and document analytics routers use
:func:`member_org_id` on a direct mount, the upload file router uses
:func:`cookie_member_org_id`, and the ticket harness router
uses ``harness_member_org_id`` on a direct mount. A
caller that is not a member gets ``403 organization_forbidden``, as in
:mod:`imbi.api.auth.autonomous`. There is no admin bypass, with one
exception: :func:`org_access` guards ``GET`` and ``PATCH
/organizations/{slug}`` and ``GET /organizations/{slug}/members`` on
``organizations_router``, and a platform operator (``is_admin``) passes
it without a membership.

A member's permissions on these routes are those of their role in that
organization only (issue #455): :func:`check_member` narrows
``AuthContext.permissions`` to them. FastAPI gives every dependency of a
request the same ``AuthContext``, and a router dependency runs before
the route's own, so each ``require_permission`` check sees the narrowed
set.
"""

import collections.abc
import hashlib
import logging
import time
import typing

import fastapi
import pydantic

from imbi.api.auth import (
    agent_api,
    autonomous,
    internal_services,
    permissions,
)
from imbi.common import graph, valkey
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

#: The org id, and whether the user with ``email`` is a member of it.
_ORG_MEMBER_QUERY: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
OPTIONAL MATCH (u:User {{email: {email}}})-[:MEMBER_OF]->(o)
RETURN o.id AS id, u IS NOT NULL AS member
"""

#: How long :func:`cached_member_org_id` keeps a positive result.
#: A user who is removed from an organization, or whose role changes,
#: can keep the old access on these routes for this long.
MEMBER_CACHE_TTL_SECONDS = 30


class _CachedMembership(pydantic.BaseModel):
    """A :func:`cached_member_org_id` entry in Valkey."""

    org_id: typing.Annotated[str, pydantic.Field(min_length=1)]
    permissions: list[str]
    #: Wall-clock (``time.time()``) end of the entry. The Valkey expiry
    #: starts when the write arrives, so a slow write can outlive it.
    expires_at: float


def organization_id(value: object, slug: str) -> str:
    """The id of an organization node, parsed.

    An organization made before nodes had an ``id`` has none. Its data
    must never be keyed as ``"None"``, so this fails closed.

    Raises:
        500: The organization has no id.

    """
    if value is None or value == '':
        LOGGER.error(
            'Organization %r has no id',
            slug,
        )
        raise fastapi.HTTPException(
            status_code=500, detail=f'Organization {slug!r} has no id'
        )
    return str(value)


async def org_permissions(
    db: graph.Graph, auth: permissions.AuthContext, org_slug: str
) -> set[str]:
    """The caller's permissions in ``org_slug``: those of their role in
    that organization, still limited by the scopes of an API key. For a
    scheduler request, also limited to the role in that organization of
    the principal accountable for the task."""
    granted: set[str] = set()
    if auth.user is not None:
        granted = await common_permissions.load_principal_permissions(
            db, 'User', 'email', auth.user.email, org_slug=org_slug
        )
    elif auth.service_account is not None:
        granted = await common_permissions.load_principal_permissions(
            db,
            'ServiceAccount',
            'slug',
            auth.service_account.slug,
            org_slug=org_slug,
        )
    if auth.on_behalf_of is not None:
        granted = common_permissions.held(
            granted,
            await common_permissions.load_principal_permissions(
                db, *auth.on_behalf_of, org_slug=org_slug
            ),
        )
    return common_permissions.held(auth.permissions, granted)


async def member_org_id(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> str:
    """Return the id of the organization when the caller is a member.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization.

    """
    return await check_member(org_slug, db, auth)


async def cookie_member_org_id(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user_cookie_fallback),
    ],
) -> str:
    """:func:`cached_member_org_id` that also accepts the access cookie.

    Only for the routes that serve upload files, which the browser
    loads as ``<img>`` subresources without an ``Authorization``
    header. Use it with ``require_permission(..., allow_cookie=True)``:
    both then get the same ``AuthContext``, so the permission check
    sees the permissions that :func:`check_member` narrowed.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization.

    """
    return await _cached_check_member(org_slug, db, auth)


async def cached_member_org_id(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> str:
    """:func:`member_org_id` that keeps a positive result for a user in
    Valkey for :data:`MEMBER_CACHE_TTL_SECONDS`. A refusal is not kept.

    Only for the document heartbeat routes, which a client calls every
    few seconds (issue #1112), and the upload file routes
    (:func:`cookie_member_org_id`). A removed or changed member keeps
    the old access for the TTL, so use it only on routes that read data
    or record the caller's own activity.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization.

    """
    return await _cached_check_member(org_slug, db, auth)


async def _cached_check_member(
    org_slug: str, db: graph.Graph, auth: permissions.AuthContext
) -> str:
    key = _member_cache_key(org_slug, auth)
    client = None
    if key is not None:
        try:
            client = valkey.get_client()
            cached = await client.get(key)
        except Exception:  # noqa: BLE001
            LOGGER.debug('membership cache read failed', exc_info=True)
            client = cached = None
        if cached is not None:
            try:
                entry = _CachedMembership.model_validate_json(cached)
            except pydantic.ValidationError:
                LOGGER.debug('discarding malformed membership cache entry')
            else:
                if time.time() < entry.expires_at:
                    auth.permissions = set(entry.permissions)
                    return entry.org_id
    # The TTL counts from the graph read, so a slow read or write does
    # not make the entry live longer than the TTL after it.
    expires_at = time.time() + MEMBER_CACHE_TTL_SECONDS
    org_id = await check_member(org_slug, db, auth)
    ttl_ms = int((expires_at - time.time()) * 1000)
    if client is not None and key is not None and ttl_ms > 0:
        try:
            await client.set(
                key,
                _CachedMembership(
                    org_id=org_id,
                    permissions=sorted(auth.permissions),
                    expires_at=expires_at,
                ).model_dump_json(),
                px=ttl_ms,
            )
        except Exception:  # noqa: BLE001
            LOGGER.debug('membership cache write failed', exc_info=True)
    return org_id


def _member_cache_key(
    org_slug: str, auth: permissions.AuthContext
) -> str | None:
    """The cache key of a membership result, or ``None`` when the
    result is not cached.

    The key has the permissions before :func:`check_member` narrows
    them, because an API key with fewer scopes gets fewer permissions.
    Only users are cached: a service account, or a request on behalf of
    another principal, has more checks than the key holds.
    """
    if auth.user is None or auth.on_behalf_of is not None:
        return None
    scopes = hashlib.sha256(
        '\n'.join(sorted(auth.permissions)).encode()
    ).hexdigest()[:16]
    return f'imbi:org-member:{org_slug}:{auth.user.email}:{scopes}'


async def forget_member_cache(org_slug: str) -> None:
    """Remove the cached membership results of ``org_slug``.

    Call this when an organization is deleted or its slug changes, so
    that a new organization with the slug does not accept a member of
    the old one. ponytail: a check that read the graph before the
    change can still write an entry after this; it expires after
    :data:`MEMBER_CACHE_TTL_SECONDS`.
    """
    try:
        client = valkey.get_client()
        keys: list[bytes | str] = [
            key  # pyright: ignore[reportUnknownVariableType]
            async for key in client.scan_iter(  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
                match=f'imbi:org-member:{org_slug}:*'
            )
        ]
        if keys:
            await client.delete(*keys)
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'membership cache purge for %r failed', org_slug, exc_info=True
        )


async def check_member(
    org_slug: str, db: graph.Graph, auth: permissions.AuthContext
) -> str:
    """Return the id of the organization when ``auth`` is a member.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization.

    """
    records = await db.execute(
        _ORG_MEMBER_QUERY,
        {
            'org_slug': org_slug,
            'email': auth.user.email if auth.user else None,
        },
        ['id', 'member'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {org_slug!r} not found',
        )
    if auth.user is None:
        await autonomous.require_organization_membership(
            db, auth, org_slug=org_slug
        )
    elif not graph.parse_agtype(records[0]['member']):
        raise autonomous.forbidden(
            'organization_forbidden',
            (
                f'Principal {auth.principal_name!r} is not a member of '
                f'organization {org_slug!r}.'
            ),
            org_slug=org_slug,
        )
    auth.permissions = await org_permissions(db, auth, org_slug)
    return organization_id(graph.parse_agtype(records[0]['id']), org_slug)


#: The id of the organization in the path, for a caller that is a member.
MemberOrgId = typing.Annotated[str, fastapi.Depends(member_org_id)]

_PROJECT_IN_ORG_QUERY: typing.LiteralString = """
MATCH (p:Project {{id: {project_id}}})
      -[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN p.id AS id
LIMIT 1
"""


async def member_project_org_id(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    org_id: MemberOrgId,
) -> str:
    """:func:`member_org_id` for routes under
    ``/organizations/{org_slug}/projects/{project_id}``.

    The project must also belong to the organization. Otherwise a
    member of one organization could use their role there on the
    project of another organization. It depends on
    :func:`member_org_id`, so a route that has both runs the
    membership check once.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization, or the project is not in it.

    """
    if not await db.execute(
        _PROJECT_IN_ORG_QUERY,
        {'project_id': project_id, 'org_slug': org_slug},
        ['id'],
    ):
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Project {project_id!r} not found in {org_slug!r}. '
                f'{agent_api.PROJECT_ID_HINT}'
            ),
        )
    return org_id


#: Router or route ``dependencies`` for a route on one project.
PROJECT_MEMBER = [fastapi.Depends(member_project_org_id)]

_SERVICE_ACCOUNT_IN_ORG_QUERY: typing.LiteralString = """
MATCH (s:ServiceAccount {{slug: {slug}, org_id: {org_id}}})
RETURN s.slug AS slug
"""


async def member_service_account_org_id(
    slug: str,
    db: graph.Pool,
    org_id: MemberOrgId,
) -> str:
    """:func:`member_org_id` for routes under
    ``/organizations/{org_slug}/service-accounts/{slug}``.

    The organization must own the service account (``org_id``). An
    account of another organization, an internal service account, or
    an account in more than one organization is not found here.

    Raises:
        403: The caller is not a member of the organization.
        404: No such organization, or it does not own the account.

    """
    if not await db.execute(
        _SERVICE_ACCOUNT_IN_ORG_QUERY,
        {'slug': slug, 'org_id': org_id},
        ['slug'],
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'Service account {slug!r} not found'
        )
    return org_id


#: Router or route ``dependencies`` for a route on one service account.
SERVICE_ACCOUNT_MEMBER = [fastapi.Depends(member_service_account_org_id)]


def org_access(
    permission: str,
) -> typing.Callable[..., collections.abc.Awaitable[permissions.AuthContext]]:
    """A dependency for a route with the organization in ``slug``.

    A platform operator (``is_admin``) passes for every organization.
    Any other caller must be a member and must hold ``permission`` in
    their role there; this narrows ``AuthContext.permissions`` to that
    role.

    Raises:
        403: The caller is not a member, or does not hold
            ``permission`` in the organization.
        404: No such organization.

    """

    async def check(
        slug: str,
        db: graph.Pool,
        auth: typing.Annotated[
            permissions.AuthContext,
            fastapi.Depends(permissions.get_current_user),
        ],
    ) -> permissions.AuthContext:
        if auth.is_admin:
            return auth
        await check_member(slug, db, auth)
        if not permissions.holds(permission, auth.permissions):
            raise fastapi.HTTPException(
                status_code=403,
                detail=f'Permission denied: {permission} required',
            )
        return auth

    check.imbi_permission = permission  # type: ignore[attr-defined]
    return check


#: The roles of the service accounts of Imbi's own services.
SERVICE_ROLES = frozenset(
    s.role_slug for s in internal_services.INTERNAL_SERVICES
)

#: Whether the role exists, and whether it is a platform role.
_ROLE_QUERY: typing.LiteralString = """
MATCH (r:Role {{slug: {role_slug}}})
RETURN coalesce(r.platform, false) AS platform
"""


def _forbidden(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=403, detail=detail)


_MEMBERS_QUERY: typing.LiteralString = """
MATCH (u:User)-[:MEMBER_OF]->(:Organization {{slug: {org_slug}}})
WHERE u.email IN {emails}
RETURN u.email AS email
"""


async def require_members(
    db: graph.Graph, org_slug: str, emails: collections.abc.Set[str]
) -> None:
    """Raise 422 unless each of ``emails`` is a member of the org."""
    if not emails:
        return
    found = {
        graph.parse_agtype(r['email'])
        for r in await db.execute(
            _MEMBERS_QUERY,
            {'org_slug': org_slug, 'emails': sorted(emails)},
            ['email'],
        )
    }
    if missing := emails - found:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'User {min(missing)!r} is not in the org',
        )


def check_held(
    auth: permissions.AuthContext, granted: set[str], what: str
) -> None:
    """Refuse when ``granted`` has a permission that the caller does not
    have. Call it after :func:`check_member`, so that
    ``auth.permissions`` is the caller's role in the organization. A
    platform operator has every permission.

    Raises:
        403: The caller does not have all of ``granted``.

    """
    if auth.is_admin:
        return
    missing = sorted(
        p for p in granted if not permissions.holds(p, auth.permissions)
    )
    if missing:
        raise _forbidden(
            f'{what} has permissions that you do not have: '
            + ', '.join(missing)
        )


async def check_assignable_role(
    db: graph.Graph, auth: permissions.AuthContext, role_slug: str
) -> None:
    """Refuse a role that the caller cannot give in an organization
    route: a platform role, a service account role, or a role with a
    permission that the caller does not have (:func:`check_held`).

    Raises:
        403: See above.
        404: No such role.

    """
    records = await db.execute(
        _ROLE_QUERY, {'role_slug': role_slug}, ['platform']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Role {role_slug!r} not found'
        )
    if (
        role_slug in SERVICE_ROLES
        or graph.parse_agtype(records[0]['platform']) is True
    ):
        raise _forbidden(
            f'Only a platform operator can assign role {role_slug!r}'
        )
    check_held(
        auth,
        await common_permissions.load_role_permissions(db, role_slug),
        f'Role {role_slug!r}',
    )


async def check_member_target(
    db: graph.Graph,
    auth: permissions.AuthContext,
    org_slug: str,
    label: common_permissions.PrincipalLabel,
    match_prop: common_permissions.PrincipalMatchProp,
    value: str,
) -> None:
    """Refuse a change to the caller's own membership, or to a member
    whose role in ``org_slug`` has a permission that the caller does
    not have (:func:`check_held`).

    Raises:
        403: See above.

    """
    own = (
        auth.user.email
        if label == 'User' and auth.user is not None
        else auth.service_account.slug
        if label == 'ServiceAccount' and auth.service_account is not None
        else None
    )
    if own == value:
        raise _forbidden('You cannot change your own membership')
    check_held(
        auth,
        await common_permissions.load_principal_permissions(
            db, label, match_prop, value, org_slug=org_slug
        ),
        f'The role of {value!r}',
    )
