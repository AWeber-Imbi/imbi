"""Permission checking and authorization dependencies.

Shared by every member that authenticates a caller: imbi-api,
imbi-assistant, and imbi-scheduler all accept
``Authorization: Bearer <JWT|ik_ key>`` and resolve the principal's
permissions from the graph. ``imbi.api.auth.permissions`` re-exports
these names and adds the resource-level (``CAN_ACCESS``) helpers, which
are specific to imbi-api's domain entities.
"""

import asyncio
import collections.abc
import datetime
import hashlib
import logging
import typing

import fastapi
import jwt
import pydantic
from fastapi import security

from imbi.common import access_log, cache, graph, models, settings
from imbi.common.auth import core, password

LOGGER = logging.getLogger(__name__)

# OAuth2 scheme for extracting Bearer tokens from Authorization header
oauth2_scheme = security.HTTPBearer(auto_error=False)

# How this module resolves Auth settings. imbi-api extends
# ``settings.Auth`` with password policy, MFA, and OAuth fields and
# keeps its own singleton, so it registers a provider pointing at
# ``imbi.api.settings.get_auth_settings`` -- a late-bound callable, so a
# test that patches that attribute still governs this path. Members
# without an extended Auth leave the default alone.
_auth_settings_provider: collections.abc.Callable[[], settings.Auth] = (
    settings.get_auth_settings
)


def set_auth_settings_provider(
    provider: collections.abc.Callable[[], settings.Auth],
) -> None:
    """Register how *this module* resolves Auth settings.

    A member with an ``Auth`` subclass must call this so token
    verification reads the same singleton the member's own code does.
    Two singletons would each auto-generate a JWT secret when
    ``IMBI_AUTH_JWT_SECRET`` is unset, and tokens minted against one
    would fail verification against the other.

    Scoped to the authentication path, and deliberately not a fix for the
    split in general: :mod:`imbi.common.access_log` and
    :mod:`imbi.common.auth.encryption` still call
    ``settings.get_auth_settings`` directly, so they read imbi-common's
    singleton even in a process that registered a provider here. Closing
    that properly means one singleton for the whole process -- a
    registerable concrete class on ``settings.get_auth_settings``, or an
    injected dependency -- which is a larger change than the auth
    extraction warranted.

    This is a process-wide mutable hook, so it is order-dependent by
    construction: the last caller wins, and in a single-process test run
    an import is enough to set it.
    """
    global _auth_settings_provider
    _auth_settings_provider = provider


def auth_settings() -> settings.Auth:
    """Return the Auth settings this process authenticates against."""
    return _auth_settings_provider()


# Name of the cookie that mirrors the access token. The SPA authenticates
# with a Bearer header on fetch/XHR; this cookie exists solely so browser
# subresource requests (``<img src>`` to the upload-serving endpoints),
# which cannot set an Authorization header, still carry credentials. It is
# set by the auth endpoints and honored only by the cookie-fallback
# dependency below.
ACCESS_COOKIE_NAME = 'imbi_access_token'


class IdentityInfo(pydantic.BaseModel):
    """A single third-party identity connection for an authenticated user."""

    plugin_slug: str
    subject: str


class AuthContext(pydantic.BaseModel):
    """Authentication context for the current request."""

    user: models.User | None = None
    service_account: models.ServiceAccount | None = None
    session_id: str | None = None
    auth_method: typing.Literal[
        'jwt', 'api_key', 'client_credentials', 'agent_api'
    ]
    #: For an agent API token (``auth_method`` ``agent_api``): the only
    #: organization that the token works in. Every other method leaves
    #: it ``None``.
    organization_id: str | None = None
    #: The surface that a user token was minted for, from the token's
    #: ``channel`` claim. Only a holder of the JWT secret can set it:
    #: imbi-slackbot sets ``slack``. ``None`` for every other token.
    channel: typing.Literal['slack'] | None = None
    #: For an agent API token, or a user token with an ``org_slug``
    #: claim (imbi-slackbot sets it): the slug of the only organization
    #: that the token works in. ``None`` for every other token.
    organization_slug: str | None = None
    #: On a route of one organization, only the permissions of the
    #: principal's role in that organization (see
    #: ``imbi.api.auth.organizations.check_member``); elsewhere, the
    #: permissions of their roles in all organizations.
    permissions: set[str] = pydantic.Field(default_factory=set)
    identities: list[IdentityInfo] = pydantic.Field(default_factory=list)

    #: Synthesized in-process rather than authenticated from a request.
    #: Only ``imbi.api.auth.principals.system_auth`` sets it, for the
    #: background workers (resync, promote watcher, backfill) that need
    #: an ``AuthContext`` to attribute their writes. Those principals
    #: hold no ``permissions`` and no ``MEMBER_OF`` edges, so the checks
    #: that bound an *externally* authenticated userless principal
    #: (``integration:act-as-service``, organization membership) would
    #: deny work the operator never asked to authorize. Never trust a
    #: value that arrived over the wire: every real authentication path
    #: leaves this ``False``.
    internal: bool = False
    #: For a request from imbi-scheduler: the principal accountable for
    #: the scheduled task, as ``(label, match_prop, value)`` for
    #: :func:`load_principal_permissions`. :func:`get_current_user` has
    #: already limited ``permissions`` to theirs. Only imbi-api also
    #: requires their membership of the organization of a route
    #: (``imbi.api.auth.organizations.check_member``). ``None`` for
    #: every other request.
    on_behalf_of: (
        tuple[
            typing.Literal['User', 'ServiceAccount'],
            typing.Literal['email', 'slug'],
            str,
        ]
        | None
    ) = None
    #: For a request from imbi-scheduler: the name of the principal
    #: accountable for the scheduled task, also for an admin or an
    #: internal principal, whose permissions
    #: :func:`narrow_to_accountable` does not limit (so it sets no
    #: ``on_behalf_of``). ``None`` for every other request.
    accountable: str | None = None

    def identity_for(self, plugin_slug: str) -> str | None:
        """Return the subject for the given plugin_slug, or None."""
        for i in self.identities:
            if i.plugin_slug == plugin_slug:
                return i.subject
        return None

    @property
    def principal_name(self) -> str:
        """Return the name of the authenticated principal."""
        if self.user:
            return self.user.email
        if self.service_account:
            return self.service_account.slug
        return 'unknown'

    @property
    def accountable_principal(self) -> str:
        """Return the name of the principal that the request acts for:
        for a scheduler request, the principal accountable for the task
        (``accountable`` or ``on_behalf_of``), else
        :attr:`principal_name`."""
        if self.accountable:
            return self.accountable
        if self.on_behalf_of:
            return self.on_behalf_of[2]
        return self.principal_name

    @property
    def is_admin(self) -> bool:
        """Return whether the principal is an admin."""
        return self.user.is_admin if self.user else False

    @property
    def require_user(self) -> models.User:
        """Return the authenticated user, raising 403 if absent.

        Use this in endpoints that require a human user (not a
        service account).
        """
        if self.user is None:
            raise fastapi.HTTPException(
                403, 'This endpoint requires user authentication'
            )
        return self.user


# M15: bounded per-process cache for successful API-key auth so a
# hot path (CI bot hammering the API with the same key) doesn't pay
# the Argon2 verify and the permission queries on every request. The
# cache value is the stored ``key_hash`` and a fully-formed
# AuthContext; the key is the SHA-256 of the raw API key string so we
# don't keep the plaintext key in memory. Each request still reads the
# APIKey node, so a revoked, rotated, deleted, or expired key fails at
# once in every process. Role and scope changes take effect within the
# TTL.
_API_KEY_CACHE_TTL_SECONDS = 60
_API_KEY_CACHE_MAX_ENTRIES = 1024
_api_key_cache: cache.LRUCache[str, tuple[str, AuthContext]] = cache.LRUCache(
    _API_KEY_CACHE_MAX_ENTRIES, ttl=_API_KEY_CACHE_TTL_SECONDS
)


def _api_key_cache_key(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def _api_key_cache_lookup(key: str, key_hash: str) -> AuthContext | None:
    """Return a cached AuthContext if present, unexpired, and stored
    for the same ``key_hash`` (a rotation changes it)."""
    entry = _api_key_cache.get(_api_key_cache_key(key))
    if entry is None or entry[0] != key_hash:
        return None
    ctx = entry[1]
    # A copy, not the cached instance. `AuthContext` is not frozen, and
    # `imbi.api.auth.organizations.check_member` narrows `permissions` to one
    # organization, so handing out the shared object would change what every
    # later request authenticating with the same API key sees.
    return ctx.model_copy(deep=True)


def _api_key_cache_store(key: str, key_hash: str, ctx: AuthContext) -> None:
    """Store a copy of an AuthContext in the bounded LRU cache.

    A copy, because the caller returns ``ctx`` to the request, which can
    change it (see :func:`_api_key_cache_lookup`).
    """
    _api_key_cache.set(
        _api_key_cache_key(key), (key_hash, ctx.model_copy(deep=True))
    )


def clear_api_key_cache() -> None:
    """Drop every cached API-key AuthContext.

    Tests use this to keep cases independent.
    """
    _api_key_cache.clear()


PrincipalLabel = typing.Literal['User', 'ServiceAccount']
PrincipalMatchProp = typing.Literal['email', 'slug']

_ALLOWED_PRINCIPAL_SELECTORS: frozenset[
    tuple[PrincipalLabel, PrincipalMatchProp]
] = frozenset(
    {
        ('User', 'email'),
        ('ServiceAccount', 'slug'),
    }
)

#: Permissions that change the platform for all organizations. Only a
#: platform operator (``User.is_admin``) or a role with
#: ``platform = true`` (the roles of the internal services) has them.
#: :func:`load_principal_permissions` ignores a grant of one from a
#: role without ``platform``.
PLATFORM_PERMISSIONS: frozenset[str] = frozenset(
    {
        'user:create',
        'user:update',
        'user:delete',
        'role:create',
        'role:update',
        'role:delete',
        'organization:create',
        'organization:delete',
        'service_account:create',
        'service_account:update',
        'service_account:delete',
        'auth_providers:read',
        'auth_providers:write',
        'admin:plugins:manage',
        'admin:dashboard:read',
        'admin:events:read',
        'blueprint:write',
        'blueprint:delete',
        'scoring_policy:write',
        'scoring_policy:delete',
        'scoring_policy:rescore_all',
    }
)

#: All permissions with this prefix are platform permissions too.
PLATFORM_PERMISSION_PREFIX = 'admin:maintenance:'


def is_platform_permission(name: str) -> bool:
    """Whether ``name`` is a platform permission."""
    return name in PLATFORM_PERMISSIONS or name.startswith(
        PLATFORM_PERMISSION_PREFIX
    )


async def load_all_permission_names(db: graph.Graph) -> set[str]:
    """Return the set of seeded ``Permission.name`` values.

    Used to validate API-key / SA-key / client-credential scope lists
    at creation time — a scope that doesn't correspond to a seeded
    permission would silently grant nothing (the auth path
    intersects scopes with the principal's actual permissions), but
    persisting bogus scopes pollutes the audit trail and hides
    typos.
    """
    records = await db.execute(
        'MATCH (p:Permission) RETURN p.name AS name',
        {},
        columns=['name'],
    )
    names: set[str] = set()
    for row in records:
        raw = graph.parse_agtype(row.get('name'))
        if isinstance(raw, str) and raw:
            names.add(raw)
    return names


async def validate_scopes(
    db: graph.Graph, scopes: collections.abc.Iterable[str]
) -> None:
    """Raise ``HTTPException(400)`` if any scope isn't a seeded Permission.

    An empty / all-scopes list (``[]``) is treated as "no restriction"
    by callers and passes validation trivially.
    """
    requested = {s for s in scopes if s}
    if not requested:
        return
    known = await load_all_permission_names(db)
    unknown = sorted(requested - known)
    if unknown:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                'Unknown scope(s): '
                + ', '.join(unknown)
                + '. Scopes must match seeded Permission names.'
            ),
        )


async def load_principal_permissions(
    db: graph.Graph,
    label: PrincipalLabel,
    match_prop: PrincipalMatchProp,
    value: str,
    org_slug: str | None = None,
) -> set[str]:
    """Get permission names granted to a principal (user or SA).

    Collects permissions from the principal's organization memberships,
    following role inheritance via ``INHERITS_FROM`` and ``GRANTS``
    relationships. With ``org_slug``, only the role in that
    organization counts; without it, the roles in all of them. A
    platform permission (:func:`is_platform_permission`) counts only
    when the role of the membership and the role that grants it both
    have ``platform = true``.

    This filter is the security guarantee for platform permissions.
    ``setup-permissions`` (``revoke_platform_grants``) and the 422 of
    the roles routes only keep the stored grants honest. Do not remove
    this filter because of them.

    Parameters:
        db: Graph database connection.
        label: Node label of the principal (``'User'`` or
            ``'ServiceAccount'``).
        match_prop: Property name on the principal used to match
            (``'email'`` for users, ``'slug'`` for service accounts).
        value: Value of ``match_prop`` identifying the principal.
        org_slug: The organization to resolve the permissions in.

    Returns:
        Set of permission names (for example, ``'blueprint:read'``).

    Raises:
        ValueError: If ``(label, match_prop)`` is not an allowed
            principal selector. ``label`` and ``match_prop`` are
            interpolated into the Cypher template, so this guard
            prevents Cypher injection via future non-constant inputs.
    """
    if (label, match_prop) not in _ALLOWED_PRINCIPAL_SELECTORS:
        raise ValueError(
            f'Unsupported principal selector: ({label!r}, {match_prop!r})'
        )
    query = (
        f'MATCH (p:{label} {{{{{match_prop}: {{value}}}}}})'
        '-[m:MEMBER_OF]->(o:Organization) '
        + ('WHERE o.slug = {org_slug} ' if org_slug is not None else '')
        + 'MATCH (r:Role {{slug: m.role}}) '
        + _ROLE_GRANTS
    )
    params = {'value': value}
    if org_slug is not None:
        params['org_slug'] = org_slug
    return await _granted(db, query, params)


async def load_role_permissions(db: graph.Graph, role: str) -> set[str]:
    """Get the permission names that the role ``role`` grants, with the
    roles that it inherits from. As :func:`load_principal_permissions`,
    a platform permission counts only when ``role`` and the role that
    grants it both have ``platform``."""
    return await _granted(
        db, 'MATCH (r:Role {{slug: {role}}}) ' + _ROLE_GRANTS, {'role': role}
    )


# The grants of the start roles ``r`` and their ancestors: all names,
# and the names that a role with ``platform = true`` grants under a
# start role with ``platform = true``. Both roles must have it: a role
# that inherits from a platform role does not get its platform
# permissions, and a platform role does not get a platform permission
# from a non-platform ancestor. Apache AGE
# does not honor the zero-hop case in variable-length paths (``*0..``),
# so the start role itself would be excluded from the traversal. Collect
# ancestors with ``*1..`` then union the start role back in.
_ROLE_GRANTS = (
    'OPTIONAL MATCH (r)-[:INHERITS_FROM*1..]->(ancestor:Role) '
    'WITH r, collect(DISTINCT ancestor) AS ancestors '
    'UNWIND ancestors + [r] AS role '
    'WITH DISTINCT r, role '
    'OPTIONAL MATCH (role)-[:GRANTS]->(perm:Permission) '
    'RETURN collect(DISTINCT perm.name), '
    'collect(DISTINCT CASE WHEN r.platform = true '
    'AND role.platform = true THEN perm.name END)'
)


async def _granted(
    db: graph.Graph, query: str, params: dict[str, str]
) -> set[str]:
    """Run a :data:`_ROLE_GRANTS` query and drop the platform
    permissions that no platform role grants."""
    records = await db.execute(
        query, params, columns=['permissions', 'platform']
    )
    if not records:
        return set()
    from_platform = _names(records[0].get('platform'))
    return {
        name
        for name in _names(records[0].get('permissions'))
        if name in from_platform or not is_platform_permission(name)
    }


def _names(value: typing.Any) -> set[str]:
    raw: typing.Any = graph.parse_agtype(value)
    if isinstance(raw, list):
        return {
            item
            for item in typing.cast(list[str | typing.Any], raw)
            if isinstance(item, str)
        }
    return set()


async def member_organizations(
    db: graph.Graph, auth: AuthContext, *, org_slug: str | None = None
) -> dict[str, str]:
    """Return the slug and ID of each organization of the caller.

    The organizations that the user or the service account is a member
    of. For a scheduler request (``on_behalf_of``), only those that the
    principal accountable for the task is a member of too. With
    ``org_slug``, only that organization. An organization with no ID is
    not included.
    """
    if auth.user is not None:
        orgs = await _organizations_of(
            db, 'User', 'email', auth.user.email, org_slug
        )
    elif auth.service_account is not None:
        orgs = await _organizations_of(
            db, 'ServiceAccount', 'slug', auth.service_account.slug, org_slug
        )
    else:
        return {}
    if auth.on_behalf_of is not None:
        shared = await _organizations_of(db, *auth.on_behalf_of, org_slug)
        orgs = {
            slug: org_id for slug, org_id in orgs.items() if slug in shared
        }
    return orgs


async def _organizations_of(
    db: graph.Graph,
    label: PrincipalLabel,
    match_prop: PrincipalMatchProp,
    value: str,
    org_slug: str | None,
) -> dict[str, str]:
    if (label, match_prop) not in _ALLOWED_PRINCIPAL_SELECTORS:
        raise ValueError(
            f'Unsupported principal selector: ({label!r}, {match_prop!r})'
        )
    query = (
        f'MATCH (:{label} {{{{{match_prop}: {{value}}}}}})'
        '-[:MEMBER_OF]->(o:Organization) WHERE o.id IS NOT NULL '
        + ('AND o.slug = {org_slug} ' if org_slug is not None else '')
        + 'RETURN DISTINCT o.slug AS slug, o.id AS id'
    )
    params = {'value': value}
    if org_slug is not None:
        params['org_slug'] = org_slug
    records = await db.execute(query, params, ['slug', 'id'])
    return {
        str(graph.parse_agtype(r['slug'])): str(graph.parse_agtype(r['id']))
        for r in records
    }


async def _load_user_identities(
    db: graph.Graph,
    user_id: str,
) -> list[IdentityInfo]:
    """Return active third-party identity connections for the user.

    Identity enrichment is auxiliary — authentication has already
    succeeded by the time this runs.  A failure here (DB hiccup,
    AGType parse error) must not turn a valid token into a 5xx, so
    all exceptions are caught, logged, and treated as "no identities".
    """
    query: typing.LiteralString = """
    MATCH (u:User {{id: {user_id}}})-[:HAS_IDENTITY]->(c:IdentityConnection)
    WHERE c.status = 'active'
    OPTIONAL MATCH (i:Integration) WHERE i.id = c.integration_id
    RETURN i.plugin AS plugin_slug, c.subject AS subject
    """
    try:
        records = await db.execute(
            query,
            {'user_id': user_id},
            ['plugin_slug', 'subject'],
        )
        result: list[IdentityInfo] = []
        for row in records:
            plugin_slug = graph.parse_agtype(row['plugin_slug'])
            subject = graph.parse_agtype(row['subject'])
            if plugin_slug and subject:
                result.append(
                    IdentityInfo(plugin_slug=plugin_slug, subject=subject)
                )
        return result
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to load identity connections for user_id=%s',
            user_id,
            exc_info=True,
        )
        return []


async def authenticate_jwt(
    db: graph.Graph,
    token: str,
    auth_settings: settings.Auth,
) -> AuthContext:
    """
    Validate a JWT, load the corresponding user and their permissions,
    and return an AuthContext.

    Parameters:
        db: Graph database connection.
        token (str): JWT access token string.
        auth_settings (settings.Auth): Configuration used to decode
            and validate the token.

    Returns:
        AuthContext: Authentication context containing the resolved
            user, the token's `jti` as `session_id`, `auth_method`
            set to `'jwt'`, and the user's permission set.

    Raises:
        fastapi.HTTPException: On token expiry, invalid token, invalid
            token type, revoked token, missing subject, user not found,
            or inactive user account.
    """
    try:
        # Decode and validate token
        claims = core.verify_token(token, auth_settings)
    except jwt.ExpiredSignatureError as err:
        raise fastapi.HTTPException(
            status_code=401, detail='Token has expired'
        ) from err
    except jwt.InvalidTokenError as err:
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid token'
        ) from err

    # Check token type
    if claims.get('type') != 'access':
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid token type'
        )

    # Check if token is revoked
    jti = claims.get('jti')
    query = 'MATCH (t:TokenMetadata {{jti: {jti}}}) RETURN t.revoked'
    records = await db.execute(query, {'jti': jti}, columns=['revoked'])
    if records:
        revoked = graph.parse_agtype(records[0].get('revoked'))
        if revoked:
            raise fastapi.HTTPException(
                status_code=401, detail='Token revoked'
            )

    # Load principal (user or service account)
    subject = claims.get('sub')
    if not subject:
        raise fastapi.HTTPException(
            status_code=401, detail='Token missing subject'
        )

    auth_method = claims.get('auth_method', 'jwt')

    if auth_method == 'client_credentials':
        # Service account token
        sa_results = await db.match(models.ServiceAccount, {'slug': subject})
        if not sa_results:
            raise fastapi.HTTPException(
                status_code=401,
                detail='Service account not found',
            )
        sa = sa_results[0]

        if not sa.is_active:
            raise fastapi.HTTPException(
                status_code=401,
                detail='Service account is inactive',
            )

        perms = await load_principal_permissions(
            db, 'ServiceAccount', 'slug', subject
        )
        # The same rule as an API key: a token without scopes has every
        # permission of the account's roles, and a token with scopes has
        # only the ones that are in both.
        scopes = str(claims.get('scope') or '').split()
        if scopes:
            perms = held(perms, set(scopes))
        return AuthContext(
            service_account=sa,
            session_id=jti,
            auth_method='client_credentials',
            permissions=perms,
        )

    # Standard user token
    user_results = await db.match(models.User, {'email': subject})
    if not user_results:
        raise fastapi.HTTPException(status_code=401, detail='User not found')
    user = user_results[0]

    # Check if user is active
    if not user.is_active:
        raise fastapi.HTTPException(
            status_code=401, detail='User account is inactive'
        )

    # Load permissions
    perms = await load_principal_permissions(db, 'User', 'email', subject)
    identities = await _load_user_identities(db, user.id)

    return AuthContext(
        user=user,
        session_id=jti,
        auth_method='jwt',
        channel='slack' if claims.get('channel') == 'slack' else None,
        organization_slug=claims.get('org_slug') or None,
        permissions=perms,
        identities=identities,
    )


async def _stamp_api_key_last_used(
    db: graph.Graph,
    key_id: str,
    auth_settings: settings.Auth,
) -> None:
    """Set last_used on the APIKey node identified by key_id.

    Skips the write atomically when the existing ``last_used`` is
    newer than ``auth_settings.last_used_throttle_seconds`` ago. The
    value only needs to be accurate to the nearest minute or so; we
    don't need to spend a graph write on every authenticated
    request. A throttle of ``0`` disables this and always writes.

    AGE's cypher() wrapper requires a RETURN clause to properly
    finalize a write operation — omitting it causes an internal
    "Entity failed to be updated" error. Failures are logged and
    swallowed: the stamp is best-effort and must not fail authentication.
    """
    now = datetime.datetime.now(datetime.UTC)
    threshold = now - datetime.timedelta(
        seconds=max(0, auth_settings.last_used_throttle_seconds)
    )
    query: typing.LiteralString = (
        'MATCH (k:APIKey {{key_id: {key_id}}})'
        ' WHERE k.last_used IS NULL OR k.last_used < {threshold}'
        ' SET k.last_used = {now} RETURN k'
    )
    try:
        await db.execute(
            query,
            {
                'key_id': key_id,
                'now': now.isoformat(),
                'threshold': threshold.isoformat(),
            },
            columns=['k'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to stamp last_used for API key %s',
            key_id,
            exc_info=True,
        )


async def authenticate_api_key(
    db: graph.Graph,
    key: str,
    auth_settings: settings.Auth,
) -> AuthContext:
    """
    Validate an API key, load the corresponding user and their
    permissions, and return an AuthContext (Phase 5).

    API keys have the format: ik_<key_id>_<secret>

    Parameters:
        db: Graph database connection.
        key (str): Full API key string.
        auth_settings (settings.Auth): Configuration for validation.

    Returns:
        AuthContext: Authentication context with user, key_id as
            session_id, auth_method set to 'api_key', and filtered
            permissions based on key scopes.

    Raises:
        fastapi.HTTPException: On invalid format, revoked key, expired
            key, invalid secret, or inactive user.
    """
    # Parse API key format: ik_<id>_<secret>
    parts = key.split('_', 2)
    if len(parts) != 3 or parts[0] != 'ik':
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid API key format'
        )

    key_id = f'ik_{parts[1]}'
    key_secret = parts[2]

    # Fetch API key and owner (User or ServiceAccount)
    query = (
        'MATCH (k:APIKey {{key_id: {key_id}}}) '
        'OPTIONAL MATCH (k)-[:OWNED_BY]->(u:User) '
        'OPTIONAL MATCH (k)-[:OWNED_BY]->(s:ServiceAccount) '
        'RETURN k, u, s'
    )
    records = await db.execute(
        query, {'key_id': key_id}, columns=['k', 'u', 's']
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid or revoked API key'
        )

    api_key_data = graph.parse_agtype(records[0]['k'])
    user_data = graph.parse_agtype(records[0]['u'])
    sa_data = graph.parse_agtype(records[0]['s'])

    if not user_data and not sa_data:
        raise fastapi.HTTPException(
            status_code=401, detail='API key owner not found'
        )

    # Check if key is revoked
    if api_key_data.get('revoked', False):
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid or revoked API key'
        )

    # Check if key is expired -- AGE stores datetime as ISO strings
    expires_at = api_key_data.get('expires_at')
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.datetime.fromisoformat(
                expires_at,
            )
        # A stored value with no offset parses naive, and comparing that to an
        # aware `now` raises `TypeError` -- which on this path would answer an
        # expired key with a 500 instead of a 401. Assume UTC, which is what
        # every writer of this property stores.
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=datetime.UTC)
        if expires_at < datetime.datetime.now(datetime.UTC):
            raise fastapi.HTTPException(
                status_code=401,
                detail='API key expired',
            )

    key_hash = api_key_data.get('key_hash')

    # M15: fast path -- a hot key (e.g. a CI bot looping requests)
    # would otherwise re-run Argon2 and the permission queries per
    # call. It comes after the revoked and expiry checks above, so
    # those take effect at once. ``_stamp_api_key_last_used`` runs
    # only on a miss, so ``last_used`` updates at most once per TTL.
    # The owner row is already loaded, so check it before a cache hit:
    # deactivating the owner then takes effect at once as well.
    owner = sa_data or user_data
    if not owner.get('is_active', True):
        raise fastapi.HTTPException(
            status_code=401,
            detail='Service account is inactive'
            if sa_data
            else 'User account is inactive',
        )

    cached = _api_key_cache_lookup(key, key_hash) if key_hash else None
    if cached is not None:
        return cached

    # Verify key secret (hashed). A row without `key_hash` is unverifiable,
    # which is a failed authentication and not a server fault -- subscripting
    # it would raise `KeyError` and answer a bad credential with a 500.
    if not key_hash or not await asyncio.to_thread(
        password.verify_password, key_secret, key_hash
    ):
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid or revoked API key'
        )

    # Resolve owner and permissions
    scopes = models.parse_scopes(
        api_key_data.get('scopes', []),
    )

    if sa_data:
        sa = models.ServiceAccount(**sa_data)
        if not sa.is_active:
            raise fastapi.HTTPException(
                status_code=401,
                detail='Service account is inactive',
            )
        all_perms = await load_principal_permissions(
            db, 'ServiceAccount', 'slug', sa.slug
        )
        filtered = held(all_perms, set(scopes)) if scopes else all_perms

        # Update last_used only after all validation passes
        await _stamp_api_key_last_used(db, key_id, auth_settings)

        ctx = AuthContext(
            service_account=sa,
            session_id=key_id,
            auth_method='api_key',
            permissions=filtered,
        )
        _api_key_cache_store(key, key_hash, ctx)
        return ctx

    user = models.User(**user_data)
    if not user.is_active:
        raise fastapi.HTTPException(
            status_code=401, detail='User account is inactive'
        )

    all_perms = await load_principal_permissions(
        db, 'User', 'email', user.email
    )
    filtered = held(all_perms, set(scopes)) if scopes else all_perms
    identities = await _load_user_identities(db, user.id)

    # Update last_used only after all validation passes
    await _stamp_api_key_last_used(db, key_id, auth_settings)

    ctx = AuthContext(
        user=user,
        session_id=key_id,
        auth_method='api_key',
        permissions=filtered,
        identities=identities,
    )
    _api_key_cache_store(key, key_hash, ctx)
    return ctx


#: The header in which imbi-scheduler names the principal accountable
#: for a scheduled task. A task cannot set it (see
#: ``docs/scheduler/tasks.md``).
SCHEDULED_TASK_ACCOUNTABLE = 'X-Imbi-Scheduled-Task-Accountable'

# Service-account slugs that `imbi-api setup-service-accounts` creates.
SCHEDULER_ACCOUNT = 'imbi-scheduler'
GATEWAY_ACCOUNT = 'imbi-gateway'
WORKFLOWS_ACCOUNT = 'imbi-workflows'
ASSISTANT_ACCOUNT = 'imbi-assistant'
SLACKBOT_ACCOUNT = 'imbi-slackbot'
PM_ACCOUNT = 'imbi-pm'
#: All the internal service accounts.
INTERNAL_ACCOUNTS = frozenset(
    {
        SCHEDULER_ACCOUNT,
        GATEWAY_ACCOUNT,
        WORKFLOWS_ACCOUNT,
        ASSISTANT_ACCOUNT,
        SLACKBOT_ACCOUNT,
        PM_ACCOUNT,
    }
)

#: Accountable principals that are Imbi's own services. Only an admin
#: can make or change the tasks that they own (system tasks and the
#: tasks of workflow schedule triggers), so those run as the scheduler
#: with no further limit.
INTERNAL_ACCOUNTABLE = frozenset({SCHEDULER_ACCOUNT, WORKFLOWS_ACCOUNT})


async def narrow_to_accountable(
    db: graph.Graph, ctx: AuthContext, accountable: str | None
) -> AuthContext:
    """Limit a scheduler request to the principal accountable for its task.

    Any user who can make a scheduled task can make one that runs as the
    scheduler's service account. Without this, that task could do what
    the account can do, in every organization that the account is a
    member of. With it, the request has only the permissions that the
    accountable principal has too, and ``check_member`` requires that
    principal's membership as well.

    The request header is honoured only from the scheduler's service
    account (see :func:`_scheduled_task_accountable`). Returns ``ctx``
    unchanged for a user. For an internal accountable principal or an
    admin, returns a copy with ``accountable`` only: the permissions
    stay, and the name stays available to checks that refuse an
    internal principal. Otherwise returns a narrowed copy, so a cached
    context is never changed.

    Returns ``ctx`` unchanged when it already has an accountable
    principal: the ``accountable`` claim of an agent API token is
    signed, and a request header must not replace it or its membership
    check.

    Raises:
        fastapi.HTTPException: 403 when the accountable principal does
            not exist or is not active.

    """
    if (
        ctx.service_account is None
        or ctx.accountable is not None
        or not accountable
    ):
        return ctx
    if accountable in INTERNAL_ACCOUNTABLE:
        return ctx.model_copy(update={'accountable': accountable})
    label: PrincipalLabel
    match_prop: PrincipalMatchProp
    principal: models.User | models.ServiceAccount | None
    if '@' in accountable:
        label, match_prop = 'User', 'email'
        users = await db.match(models.User, {'email': accountable})
        principal = users[0] if users else None
    else:
        label, match_prop = 'ServiceAccount', 'slug'
        accounts = await db.match(models.ServiceAccount, {'slug': accountable})
        principal = accounts[0] if accounts else None
    if principal is None or not principal.is_active:
        LOGGER.warning(
            'Refusing a scheduled task request for %r: not an active '
            'principal',
            accountable,
        )
        raise fastapi.HTTPException(
            status_code=403,
            detail=(
                f'The principal accountable for this scheduled task '
                f'({accountable!r}) is not active.'
            ),
        )
    if isinstance(principal, models.User) and principal.is_admin:
        return ctx.model_copy(update={'accountable': accountable})
    granted = await load_principal_permissions(
        db, label, match_prop, accountable
    )
    return ctx.model_copy(
        update={
            'permissions': held(ctx.permissions, granted),
            'on_behalf_of': (label, match_prop, accountable),
            'accountable': accountable,
        }
    )


def _scheduled_task_accountable(
    ctx: AuthContext, request: fastapi.Request
) -> str | None:
    """Return the :data:`SCHEDULED_TASK_ACCOUNTABLE` header only for the
    scheduler's service account. The accountable principal is an
    identity (attribution, ``who`` checks), so another service account
    must not name one (#1316)."""
    if (
        ctx.service_account is None
        or ctx.service_account.slug != SCHEDULER_ACCOUNT
    ):
        return None
    return request.headers.get(SCHEDULED_TASK_ACCOUNTABLE)


async def get_current_user(
    request: fastapi.Request,
    db: graph.Pool,
    credentials: security.HTTPAuthorizationCredentials
    | None = fastapi.Depends(oauth2_scheme),  # noqa: B008
) -> AuthContext:
    """FastAPI dependency to get the current authenticated user.

    Supports both JWT and API key authentication. API keys are
    detected by the 'ik_' prefix.

    Args:
        db: Graph database connection (injected by FastAPI).
        credentials: HTTP Bearer credentials from Authorization
            header.

    Returns:
        AuthContext with user and permissions

    Raises:
        fastapi.HTTPException: If authentication fails

    """
    if not credentials:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Missing authentication credentials',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    ctx = await _authenticate_token(
        db, credentials.credentials, auth_settings()
    )
    return await narrow_to_accountable(
        db, ctx, _scheduled_task_accountable(ctx, request)
    )


#: Set by :func:`accept_agent_api_tokens`. A service that does not set
#: it refuses every agent API token.
_agent_api_accepted = False


def accept_agent_api_tokens() -> None:
    """Accept agent API tokens (ADR 0022, harness plan P7) in this
    service. imbi-api calls it, and refuses them on its auth, token,
    service account, role, secret, and harness routes."""
    global _agent_api_accepted
    _agent_api_accepted = True


async def authenticate_agent_api(
    db: graph.Graph, token: str, auth_settings: settings.Auth
) -> AuthContext:
    """Authenticate an agent API token as its service account, with the
    roles of that service account, in the token's organization only.
    A token with an ``accountable`` claim also has only the permissions
    of that principal (:func:`narrow_to_accountable`).

    Raises:
        fastapi.HTTPException: 401 when the token is not valid, has
            expired (its lease), or its service account is inactive.

    """
    try:
        claims = core.verify_agent_api_token(token, auth_settings)
    except jwt.ExpiredSignatureError as err:
        raise fastapi.HTTPException(
            status_code=401, detail='Token has expired'
        ) from err
    except jwt.InvalidTokenError as err:
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid token'
        ) from err
    accounts = await db.match(models.ServiceAccount, {'slug': claims['sub']})
    if not accounts or not accounts[0].is_active:
        raise fastapi.HTTPException(
            status_code=401, detail='Service account is inactive'
        )
    ctx = AuthContext(
        service_account=accounts[0],
        session_id=str(claims['jti']),
        auth_method='agent_api',
        organization_id=str(claims['org']),
        organization_slug=str(claims['org_slug']),
        permissions=await load_principal_permissions(
            db, 'ServiceAccount', 'slug', str(claims['sub'])
        ),
    )
    return await narrow_to_accountable(db, ctx, claims.get('accountable'))


async def _authenticate_token(
    db: graph.Graph,
    token: str,
    auth_settings: settings.Auth,
) -> AuthContext:
    """Resolve an AuthContext from a raw bearer token.

    Detects the API key format (``ik_<id>_<secret>``), an agent API
    token, and otherwise treats the token as a JWT.
    """
    if core.is_agent_api_token(token):
        if not _agent_api_accepted:
            raise fastapi.HTTPException(
                status_code=401, detail='Invalid token'
            )
        return await authenticate_agent_api(db, token, auth_settings)
    if token.startswith('ik_'):
        ctx = await authenticate_api_key(db, token, auth_settings)
        # Cache the key's owner so imbi-common's access log renders the
        # person (email / service-account slug) instead of the opaque
        # ``ik_<id>`` it parses from the Authorization header.
        access_log.remember_api_key_principal(
            ctx.session_id or '', ctx.principal_name
        )
        return ctx
    return await authenticate_jwt(db, token, auth_settings)


async def get_current_user_cookie_fallback(
    db: graph.Pool,
    request: fastapi.Request,
    credentials: security.HTTPAuthorizationCredentials
    | None = fastapi.Depends(oauth2_scheme),  # noqa: B008
) -> AuthContext:
    """Like ``get_current_user`` but also accepts the access cookie.

    Browser subresource requests (e.g. ``<img src>``) cannot set an
    ``Authorization`` header, so for the upload-serving GET endpoints the
    access token is also read from the :data:`ACCESS_COOKIE_NAME` cookie
    when the header is absent. The Bearer header still takes precedence.

    Raises:
        fastapi.HTTPException: If neither a header nor cookie token is
            present.

    """
    token = (
        credentials.credentials
        if credentials
        else request.cookies.get(ACCESS_COOKIE_NAME)
    )
    if not credentials and token and core.is_agent_api_token(token):
        # A runner sends it as a header only.
        token = None
    if not token:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Missing authentication credentials',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    ctx = await _authenticate_token(db, token, auth_settings())
    if not credentials and ctx.organization_slug:
        # agent_api.guard reads only the header, so a token that works
        # in only one organization must come as a header.
        raise fastapi.HTTPException(
            status_code=401,
            detail='Missing authentication credentials',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    return await narrow_to_accountable(
        db, ctx, _scheduled_task_accountable(ctx, request)
    )


def holds(permission: str, held: collections.abc.Container[str]) -> bool:
    """Whether ``held`` has ``permission``, or its old name (ADR 0028).

    A holder of ``agent_task:read`` holds ``ticket:read``.
    ``setup-permissions`` removes the ``agent_task`` permissions and
    grants (release B), but the scopes of API keys and client
    credentials can still name them, and a custom role has them until
    ``setup-permissions`` runs.
    """
    # ponytail: keep until no API key scope names `agent_task:*`;
    # rewriting the stored scopes would let this go.
    return permission in held or (
        permission.startswith('ticket:')
        and 'agent_task:' + permission.removeprefix('ticket:') in held
    )


def held(
    permissions: collections.abc.Iterable[str],
    granted: collections.abc.Container[str],
) -> set[str]:
    """The names in ``permissions`` that ``granted`` also has, by
    :func:`holds`: an intersection where an old name in ``granted``
    counts for its ``ticket:*`` name (ADR 0028)."""
    return {p for p in permissions if holds(p, granted)}


def require_permission(
    permission: str,
    *,
    allow_cookie: bool = False,
) -> typing.Callable[[AuthContext], collections.abc.Awaitable[AuthContext]]:
    """
    Create a FastAPI dependency that enforces a specific permission.

    The returned dependency validates the current request's AuthContext:
    admin users bypass the check; otherwise the dependency ensures the
    required permission is present and returns the AuthContext when
    allowed.

    Parameters:
        permission (str): Permission name to require (e.g.,
            "blueprint:read").
        allow_cookie (bool): When True, the access token may also be
            supplied via the :data:`ACCESS_COOKIE_NAME` cookie instead of
            the Authorization header. Intended only for endpoints loaded
            as browser subresources (``<img src>``), which cannot send a
            Bearer header.

    Returns:
        Callable[[AuthContext], Awaitable[AuthContext]]: A dependency
            callable that returns the current AuthContext when the user
            has the required permission.

    Raises:
        fastapi.HTTPException: Raised with status code 403 if the
            current user lacks the required permission.
    """
    resolver = (
        get_current_user_cookie_fallback if allow_cookie else get_current_user
    )

    async def check_permission(
        auth: typing.Annotated[AuthContext, fastapi.Depends(resolver)],
    ) -> AuthContext:
        """Enforce that the principal has the required permission.

        Admin users bypass checks. Service accounts never bypass.

        Returns:
            AuthContext when the permission is granted.

        """
        if auth.is_admin:
            return auth

        if not holds(permission, auth.permissions):
            LOGGER.warning(
                'Permission denied: principal=%s permission=%s',
                auth.principal_name,
                permission,
            )
            raise fastapi.HTTPException(
                status_code=403,
                detail=f'Permission denied: {permission} required',
            )
        return auth

    # Expose the required permission for schema generation. Permission
    # enforcement lives in a closure, so it is otherwise invisible to
    # ``app.openapi()``; ``openapi.py`` reads this attribute to stamp
    # ``x-imbi-permission`` for AI consumers building per-caller
    # toolsets.
    check_permission.imbi_permission = permission  # type: ignore[attr-defined]

    return check_permission
