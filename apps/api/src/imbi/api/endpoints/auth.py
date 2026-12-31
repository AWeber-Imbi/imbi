"""Authentication endpoints for login, token refresh, and logout."""

import asyncio
import datetime
import html
import logging
import secrets
import string
import typing
from urllib import parse as urlparse

import fastapi
import jwt
import limits
import psycopg
import pydantic
from valkey import asyncio as valkey_module

from imbi.api import models, realtime, settings
from imbi.api.auth import (
    authorization_codes,
    local_auth,
    login_providers,
    oauth_clients,
    permissions,
    tokens,
)
from imbi.api.auth import models as auth_models
from imbi.api.auth import password as password_auth
from imbi.api.auth.totp import (
    claim_totp_step,
    fetch_totp_secret,
    verify_totp_code,
)
from imbi.api.domain import models as domain_models
from imbi.api.endpoints import _request_urls, users
from imbi.api.identity import flows as identity_flows
from imbi.api.identity import repository as identity_repository
from imbi.api.middleware import rate_limit
from imbi.api.scoring import OptionalValkeyClient
from imbi.common import graph
from imbi.common import realtime as events
from imbi.common.auth import core
from imbi.common.plugins import errors as plugin_errors

LOGGER = logging.getLogger(__name__)

# Pre-computed dummy Argon2 hash used to keep login timing constant when
# the supplied email does not match an authenticable user. Without this,
# the existence of a user (vs. service-account, OAuth-only, or unknown
# email) could be inferred from the response time.
_DUMMY_PASSWORD_HASH = password_auth.hash_password(secrets.token_hex(32))

# Rate-limit bucket shared by /auth/token/refresh and the refresh_token
# grant of /auth/token.
_REFRESH_LIMIT_SCOPE = 'token-refresh'
# Rate-limit bucket for the other grants of /auth/token.
_TOKEN_LIMIT_SCOPE = 'token'
_TOKEN_LIMIT = '10/minute'


def _redact_email(email: str) -> str:
    """Return a log-safe representation of an email address.

    Preserves the domain and the first character of the local part so
    failures can still be triaged (e.g. all-from-one-domain scans) while
    keeping the local part — which is user-supplied PII on the failure
    path — out of the log stream.
    """
    if not email or '@' not in email:
        return '<redacted>'
    local, _, domain = email.partition('@')
    prefix = local[:1] if local else ''
    return f'{prefix}***@{domain}'


def _is_safe_redirect_uri(
    redirect_uri: str, allowed_origins: list[str]
) -> bool:
    """Return whether *redirect_uri* is a safe post-login destination.

    The OAuth callback hands freshly-minted tokens to this URI, so a
    caller-controlled value is an account-takeover vector (tokens
    exfiltrated to an attacker host). Only two shapes are allowed:

    * a same-origin relative path — a single leading ``/`` that is not a
      scheme-relative ``//host`` or a ``/\\`` backslash trick; and
    * an absolute ``http(s)`` URL whose ``scheme://host[:port]`` origin is
      in the configured CORS allow-list (the trusted front-ends).

    Everything else (arbitrary absolute URLs, ``javascript:``/``data:``
    schemes, embedded whitespace browsers may strip) is rejected.
    """
    if not redirect_uri or any(c.isspace() for c in redirect_uri):
        return False
    if redirect_uri.startswith('/'):
        return not redirect_uri.startswith(('//', '/\\'))
    parsed = urlparse.urlparse(redirect_uri)
    if parsed.scheme in ('http', 'https') and parsed.netloc:
        return f'{parsed.scheme}://{parsed.netloc}' in allowed_origins
    return False


_REFRESH_COOKIE = 'imbi_refresh_token'


def _refresh_cookie_path() -> str:
    """Browser-visible path the refresh cookie is scoped to.

    The auth router is mounted at ``/auth`` within the app, but the app is
    served behind the public ``IMBI_API_URL`` prefix (``/api`` in
    deployment, empty in dev-loopback). The cookie ``Path`` is matched by
    the browser against the public URL, so it must include that prefix or
    the cookie is never sent to ``{prefix}/auth/token/refresh``.
    """
    return f'{settings.get_server_config().api_prefix}/auth'


def _set_refresh_cookie(
    response: fastapi.Response, refresh_token: str
) -> None:
    """Store the refresh token in an HttpOnly cookie (C2).

    Keeps the long-lived refresh token out of JS-readable storage and out
    of the OAuth callback URL fragment (where it would otherwise leak via
    browser history, the Referer header, and logs). Scoped to the auth
    endpoints so it is only sent to token-refresh and logout. ``Secure``
    is set outside development; ``SameSite=Strict`` is safe because the UI
    and API are served from one origin behind the ingress.
    """
    auth_settings = settings.get_auth_settings()
    response.set_cookie(
        _REFRESH_COOKIE,
        refresh_token,
        max_age=auth_settings.refresh_token_expire_seconds,
        path=_refresh_cookie_path(),
        httponly=True,
        secure=settings.get_server_config().environment != 'development',
        samesite='strict',
    )


def _clear_refresh_cookie(response: fastapi.Response) -> None:
    """Remove the refresh-token cookie (logout)."""
    response.delete_cookie(_REFRESH_COOKIE, path=_refresh_cookie_path())


def _access_cookie_path() -> str:
    """Browser-visible path the access cookie is scoped to.

    Unlike the refresh cookie (scoped to ``/auth``), the access cookie must
    reach the upload-serving GET endpoints
    (``{prefix}/organizations/{org_slug}/uploads/...``) so the
    browser includes it on ``<img>`` requests, which cannot carry an
    ``Authorization`` header. Scope it to the whole API prefix (``/`` in the
    dev-loopback case where the prefix is empty).
    """
    return settings.get_server_config().api_prefix or '/'


def _set_access_cookie(response: fastapi.Response, access_token: str) -> None:
    """Mirror the access token into a short-lived cookie.

    The SPA still sends the access token as a Bearer header on fetch/XHR;
    this cookie exists only so browser subresource requests (``<img src>``
    to the upload-serving endpoints) carry credentials. Its lifetime
    matches the access-token TTL and it is refreshed on every token
    rotation. ``Secure`` outside development; ``SameSite=Strict`` is safe
    because the UI and API share one origin behind the ingress.
    """
    auth_settings = settings.get_auth_settings()
    response.set_cookie(
        permissions.ACCESS_COOKIE_NAME,
        access_token,
        max_age=auth_settings.access_token_expire_seconds,
        path=_access_cookie_path(),
        httponly=True,
        secure=settings.get_server_config().environment != 'development',
        samesite='strict',
    )


def _clear_access_cookie(response: fastapi.Response) -> None:
    """Remove the access-token cookie (logout)."""
    response.delete_cookie(
        permissions.ACCESS_COOKIE_NAME, path=_access_cookie_path()
    )


auth_router = fastapi.APIRouter(prefix='/auth', tags=['Authentication'])


@auth_router.get(
    '/providers', response_model=auth_models.AuthProvidersResponse
)
async def get_auth_providers(
    db: graph.Pool,
) -> auth_models.AuthProvidersResponse:
    """Get available authentication providers configuration.

    Returns a list of enabled authentication providers to allow the UI
    to dynamically configure the login interface.

    Returns:
        AuthProvidersResponse: List of providers with configuration

    """
    providers: list[auth_models.AuthProvider] = []

    # Local password authentication is a database-stored toggle.
    local_config = await local_auth.get_config(db)
    if local_config.enabled:
        providers.append(
            auth_models.AuthProvider(
                id='local',
                type='password',
                name='Email/Password',
                enabled=True,
                icon='lock',
            )
        )

    apps = await login_providers.list_login_apps(db, enabled_only=True)
    icon_for: dict[str, str] = {
        'google': 'si-google',
        'github': 'si-github',
        'oidc': 'key-round',
    }
    for app in apps:
        providers.append(
            auth_models.AuthProvider(
                id=app.slug,
                type='oauth',
                name=app.name,
                enabled=True,
                auth_url=f'/auth/oauth/{app.slug}',
                icon=icon_for.get(app.oauth_app_type, 'key-round'),
            )
        )

    return auth_models.AuthProvidersResponse(
        providers=providers,
        default_redirect='/dashboard',
    )


async def _authorization_code_grant(
    db: graph.Graph,
    valkey_client: valkey_module.Valkey | None,
    *,
    code: str | None,
    redirect_uri: str | None,
    client_id: str | None,
    code_verifier: str | None,
) -> models.OAuth2TokenResponse:
    """Exchange a PKCE authorization code for an Imbi token pair."""
    if not (code and redirect_uri and client_id and code_verifier):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Missing authorization_code parameters',
        )
    if valkey_client is None:
        # Codes live in Valkey; without it single-use cannot be enforced,
        # so fail closed rather than trust an unverifiable code.
        raise fastapi.HTTPException(
            status_code=503,
            detail='Authorization code store unavailable',
        )
    client = await oauth_clients.get_client(db, client_id)
    if client is None:
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid client_id'
        )
    payload = await authorization_codes.consume_code(valkey_client, code)
    if payload is None:
        raise fastapi.HTTPException(
            status_code=400, detail='Invalid or expired authorization code'
        )
    if (
        payload['client_id'] != client_id
        or payload['redirect_uri'] != redirect_uri
    ):
        raise fastapi.HTTPException(
            status_code=400, detail='Authorization code does not match request'
        )
    if not authorization_codes.verify_pkce(
        code_verifier, payload['code_challenge']
    ):
        raise fastapi.HTTPException(
            status_code=400, detail='PKCE verification failed'
        )

    auth_settings = settings.get_auth_settings()
    claims: dict[str, typing.Any] = {'auth_method': 'oauth'}
    # The organization the user picked on the consent page: the token
    # works only there (ADR 0035). A code issued before the upgrade has
    # no org_slug key.
    if payload.get('org_slug'):
        claims['org_slug'] = payload['org_slug']
    try:
        access_token, refresh_token_value, _ = await tokens.issue_token_pair(
            db,
            principal_type='user',
            principal_id=payload['principal_id'],
            auth_settings=auth_settings,
            extra_claims=claims,
        )
    except tokens.PrincipalNotFoundError as err:
        raise fastapi.HTTPException(
            status_code=400, detail='User no longer exists'
        ) from err
    LOGGER.info(
        'OAuth code exchanged for %s (client %s)',
        _redact_email(payload['principal_id']),
        client_id,
    )
    return models.OAuth2TokenResponse(
        access_token=access_token,
        token_type='bearer',
        expires_in=auth_settings.access_token_expire_seconds,
        scope=payload['scope'],
        refresh_token=refresh_token_value,
    )


def _refresh_limit() -> str:
    return settings.get_auth_settings().rate_limit_token_refresh


def _hit_limits(request: fastapi.Request, value: str, scope: str) -> None:
    """Count the request against ``value`` in the ``scope`` bucket.

    /auth/token chooses its limit from the form's ``grant_type``, which
    a slowapi decorator cannot see, so it counts hits here. The value
    can hold several limits (e.g. "10/minute;100/hour"). Build the
    storage key the same way as slowapi's __evaluate_limits (optional
    key prefix, client key, scope), and like slowapi, stop at the first
    limit that is exceeded.

    Raises:
        429: A limit is exceeded.

    """
    limiter = rate_limit.limiter
    if not limiter.enabled:
        return
    key = [rate_limit.get_rate_limit_key(request), scope]
    # slowapi has no public accessor for the key prefix.
    prefix = limiter._key_prefix  # pyright: ignore[reportPrivateUsage]
    if prefix:
        key.insert(0, prefix)
    for item in limits.parse_many(value):
        if not limiter.limiter.hit(item, *key):
            raise fastapi.HTTPException(
                status_code=429, detail=f'Rate limit exceeded: {item}'
            )


async def _refresh_token_grant(
    request: fastapi.Request,
    db: graph.Graph,
    refresh_token_value: str | None,
) -> models.OAuth2TokenResponse:
    """Rotate a refresh token presented via the OAuth token endpoint."""
    auth_settings = settings.get_auth_settings()
    # Count this grant in the same bucket as /auth/token/refresh, so the
    # /auth/token route cannot bypass IMBI_AUTH_RATE_LIMIT_TOKEN_REFRESH.
    _hit_limits(
        request, auth_settings.rate_limit_token_refresh, _REFRESH_LIMIT_SCOPE
    )
    if not refresh_token_value:
        raise fastapi.HTTPException(
            status_code=400, detail='Missing refresh_token'
        )
    access_token, new_refresh_token = await _rotate_refresh_token(
        db, refresh_token_value, auth_settings
    )
    return models.OAuth2TokenResponse(
        access_token=access_token,
        token_type='bearer',
        expires_in=auth_settings.access_token_expire_seconds,
        refresh_token=new_refresh_token,
    )


async def verify_client_credential(
    db: graph.Graph, client_id: str | None, client_secret: str | None
) -> tuple[dict[str, typing.Any], models.ServiceAccount]:
    """Check a service account client credential.

    Return the credential and its active service account.

    Raises:
        401: The credential is unknown, revoked, expired, or wrong, or
            the service account is inactive.

    """
    if not client_id or not client_secret:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Invalid client credentials',
        )

    # Fetch credential with owning service account
    query: typing.LiteralString = """
    MATCH (c:ClientCredential {{client_id: {client_id}}})
          -[:OWNED_BY]->(s:ServiceAccount)
    RETURN c, s
    """
    records = await db.execute(
        query,
        {'client_id': client_id},
        ['c', 's'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Invalid client credentials',
        )

    cred_data = graph.parse_agtype(records[0]['c'])
    sa_data = graph.parse_agtype(records[0]['s'])

    # Check revoked
    if cred_data.get('revoked', False):
        raise fastapi.HTTPException(
            status_code=401,
            detail='Client credential has been revoked',
        )

    # Check expired -- AGE stores datetime as ISO strings
    expires_at = cred_data.get('expires_at')
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.datetime.fromisoformat(
                expires_at,
            )
        if expires_at < datetime.datetime.now(datetime.UTC):
            raise fastapi.HTTPException(
                status_code=401,
                detail='Client credential has expired',
            )

    # Verify secret
    if not await asyncio.to_thread(
        password_auth.verify_password,
        client_secret,
        cred_data['client_secret_hash'],
    ):
        raise fastapi.HTTPException(
            status_code=401,
            detail='Invalid client credentials',
        )

    # Check service account is active
    sa = models.ServiceAccount(**sa_data)
    if not sa.is_active:
        raise fastapi.HTTPException(
            status_code=401,
            detail='Service account is inactive',
        )

    return cred_data, sa


@auth_router.post('/token', response_model=models.OAuth2TokenResponse)
async def token(
    request: fastapi.Request,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    grant_type: typing.Annotated[str, fastapi.Form()],
    client_id: typing.Annotated[str | None, fastapi.Form()] = None,
    client_secret: typing.Annotated[str | None, fastapi.Form()] = None,
    scope: typing.Annotated[str | None, fastapi.Form()] = None,
    code: typing.Annotated[str | None, fastapi.Form()] = None,
    redirect_uri: typing.Annotated[str | None, fastapi.Form()] = None,
    code_verifier: typing.Annotated[str | None, fastapi.Form()] = None,
    refresh_token: typing.Annotated[str | None, fastapi.Form()] = None,
) -> models.OAuth2TokenResponse:
    """OAuth2 token endpoint (RFC 6749), form-encoded.

    Dispatches on ``grant_type``:

    * ``authorization_code`` -- exchange a PKCE-protected code minted by
      ``/auth/authorize`` for an Imbi access+refresh pair (public client,
      no secret).
    * ``refresh_token`` -- rotate an Imbi refresh token.
    * ``client_credentials`` -- service-account machine-to-machine grant
      (requires ``client_id`` + ``client_secret``).

    Returns:
        OAuth2TokenResponse with access and (for code/refresh) refresh
        tokens.

    """
    # The refresh_token grant uses only the configured refresh limit.
    # The other grants share a fixed limit.
    if grant_type == 'refresh_token':
        return await _refresh_token_grant(request, db, refresh_token)
    _hit_limits(request, _TOKEN_LIMIT, _TOKEN_LIMIT_SCOPE)
    if grant_type == 'authorization_code':
        return await _authorization_code_grant(
            db,
            valkey_client,
            code=code,
            redirect_uri=redirect_uri,
            client_id=client_id,
            code_verifier=code_verifier,
        )
    if grant_type != 'client_credentials':
        raise fastapi.HTTPException(
            status_code=400,
            detail='Unsupported grant_type',
        )
    cred_data, sa = await verify_client_credential(
        db, client_id, client_secret
    )

    # Resolve scopes
    cred_scopes: set[str] = set(
        models.parse_scopes(cred_data.get('scopes', []))
    )
    requested_scopes: set[str] = set(scope.split()) if scope else set()
    if requested_scopes and cred_scopes:
        granted_scopes: set[str] = requested_scopes & cred_scopes
    elif cred_scopes:
        granted_scopes = cred_scopes
    else:
        granted_scopes = requested_scopes
    # A token with no scope claim gets all of the service account's
    # permissions, so an empty grant must not issue a token.
    if requested_scopes and not granted_scopes:
        raise fastapi.HTTPException(
            status_code=400,
            detail='invalid_scope',
        )

    # Create tokens
    auth_settings = settings.get_auth_settings()
    extra_claims: dict[str, typing.Any] = {
        'auth_method': 'client_credentials',
    }
    if granted_scopes:
        extra_claims['scope'] = ' '.join(sorted(granted_scopes))
    access_token, refresh_token, _ = await tokens.issue_token_pair(
        db,
        principal_type='service_account',
        principal_id=sa.slug,
        auth_settings=auth_settings,
        extra_claims=extra_claims,
    )

    # Update last_used on credential, last_authenticated on SA. Skip a
    # value set in the last minute: a burst of token requests then
    # writes each vertex once, and a request that lost the update race
    # matches nothing when the graph client retries it. Each vertex
    # has its own query, so a recent credential stamp does not stop
    # the service-account stamp of a different credential.
    now = datetime.datetime.now(datetime.UTC)
    params = {
        'client_id': client_id,
        'now': now.isoformat(),
        'stale': (now - datetime.timedelta(minutes=1)).isoformat(),
    }
    credential_query: typing.LiteralString = """
    MATCH (c:ClientCredential {{client_id: {client_id}}})
    WHERE c.last_used IS NULL OR c.last_used < {stale}
    SET c.last_used = {now}
    """
    await db.execute(credential_query, params)
    service_account_query: typing.LiteralString = """
    MATCH (:ClientCredential {{client_id: {client_id}}})
          -[:OWNED_BY]->(s:ServiceAccount)
    WHERE s.last_authenticated IS NULL OR s.last_authenticated < {stale}
    SET s.last_authenticated = {now}
    """
    await db.execute(service_account_query, params)

    LOGGER.info(
        'Client credentials token issued for service '
        'account %s (client_id=%s)',
        sa.slug,
        client_id,
    )

    scope_str: str | None = (
        ' '.join(sorted(granted_scopes)) if granted_scopes else None
    )

    return models.OAuth2TokenResponse(
        access_token=access_token,
        token_type='bearer',
        expires_in=auth_settings.access_token_expire_seconds,
        scope=scope_str,
        refresh_token=refresh_token,
    )


def _principal_from_token(token: str) -> str | None:
    """Return the subject of a valid Imbi *access* token, else None.

    A token that an OAuth client holds is not a user session. This
    includes a token bound to one organization and a token from the
    authorization-code grant with no organization. Such a token must
    not approve a client without the user's action.
    """
    try:
        payload = core.verify_token(token, settings.get_auth_settings())
    except jwt.InvalidTokenError:
        return None
    if (
        payload.get('type') != 'access'
        or payload.get('org_slug')
        or payload.get('auth_method')
    ):
        return None
    sub = payload.get('sub')
    return sub if isinstance(sub, str) else None


def _authorize_request_principal(request: fastapi.Request) -> str | None:
    """Identify the logged-in Imbi user for an /authorize request.

    Prefers a Bearer access token, falling back to the access cookie the
    SPA sets after login. Returns the subject (email) or ``None`` when no
    valid access token is present.
    """
    authz = request.headers.get('authorization', '')
    if authz.lower().startswith('bearer '):
        principal = _principal_from_token(authz[7:].strip())
        if principal:
            return principal
    cookie = request.cookies.get(permissions.ACCESS_COOKIE_NAME)
    return _principal_from_token(cookie) if cookie else None


def _public_authorize_url(request: fastapi.Request) -> str:
    """Absolute, public URL of this /authorize request (for return_to)."""
    base = _request_urls.public_base_url_for_request(request)
    query = request.url.query
    suffix = f'?{query}' if query else ''
    return f'{base}/auth/authorize{suffix}'


def _login_redirect_url(request: fastapi.Request, return_to: str) -> str:
    """SPA login URL that returns to *return_to* after authentication.

    The login page is the SPA served on the same host as this request, so
    the redirect targets the request's trusted origin -- which keeps the
    login leg same-origin whether the deployment is fronted by one host or
    several. Falls back to ``ui_url`` (empty -> a relative ``/login`` the
    browser resolves against the current host) when the origin is untrusted.
    """
    base = _request_urls.request_origin(request)
    if base is None:
        base = settings.get_server_config().ui_url
    return f'{base}/login?{urlparse.urlencode({"return_to": return_to})}'


def _redirect_to_client(
    redirect_uri: str, params: dict[str, str], state: str | None
) -> fastapi.responses.RedirectResponse:
    """Redirect to a validated client redirect URI with *params*."""
    if state:
        params = {**params, 'state': state}
    sep = '&' if '?' in redirect_uri else '?'
    return fastapi.responses.RedirectResponse(
        url=f'{redirect_uri}{sep}{urlparse.urlencode(params)}',
        status_code=302,
    )


async def _issue_code_redirect(
    valkey_client: valkey_module.Valkey,
    pending: authorization_codes.ConsentPayload,
    org_slug: str | None,
) -> fastapi.responses.RedirectResponse:
    """Issue an authorization code for the organization ``org_slug``
    and send it to the client."""
    code = await authorization_codes.issue_code(
        valkey_client,
        client_id=pending['client_id'],
        redirect_uri=pending['redirect_uri'],
        code_challenge=pending['code_challenge'],
        principal_id=pending['principal_id'],
        scope=pending['scope'],
        org_slug=org_slug,
    )
    LOGGER.info(
        'Issued authorization code for client %s to %s',
        pending['client_id'],
        _redact_email(pending['principal_id']),
    )
    return _redirect_to_client(
        pending['redirect_uri'], {'code': code}, pending['state']
    )


_CONSENT_PAGE = string.Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize application - Imbi</title>
<style>
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1a1a1a;--muted:#6b6b6b;
--border:#d4d4d4;--card:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--fg:#ececec;
--muted:#a0a0a0;--border:#3a3a3a;--card:#1c1c1c}}
body{margin:0;min-height:100vh;display:flex;align-items:center;
justify-content:center;background:var(--bg);color:var(--fg);
font:14px/1.5 system-ui,sans-serif}
main{width:100%;max-width:420px;margin:16px;padding:24px;
background:var(--card);border:0.5px solid var(--border);border-radius:8px}
h1{font-size:16px;margin:0 0 16px;overflow-wrap:anywhere}
.label{color:var(--muted);font-size:12px;text-transform:uppercase}
.host{font:600 18px/1.3 ui-monospace,monospace;overflow-wrap:anywhere;
margin:4px 0 16px}
.warn{border:0.5px solid #d97706;color:#b45309;padding:8px 12px;
border-radius:6px;background:rgba(245,158,11,.08)}
.actions{display:flex;gap:8px;justify-content:flex-end;margin-top:20px}
button{font:inherit;padding:6px 14px;border-radius:6px;cursor:pointer;
border:0.5px solid var(--border);background:transparent;color:var(--fg)}
button.approve{background:#f59e0b;border-color:#d97706;color:#1a1a1a}
select{font:inherit;width:100%;margin:4px 0 0;padding:6px;
border-radius:6px;border:0.5px solid var(--border);background:var(--card);
color:var(--fg)}
</style></head><body><main>
<h1>Authorize $client_name?</h1>
<div class="label">Sign-in result goes to</div>
<div class="host">$redirect_host</div>
<p class="warn"><strong>Not verified.</strong> This application registered
itself, so Imbi cannot confirm its name. Approve only if you started this
sign-in and you trust $redirect_host.</p>
<p>If you approve, this application can use Imbi as
<strong>$principal</strong>, with all of your access$org_scope.</p>
<form method="post" action="authorize">
<input type="hidden" name="consent_token" value="$consent_token">
$org_field
<div class="actions">
<button type="submit" name="decision" value="deny">Deny</button>
<button type="submit" name="decision" value="approve"
 class="approve">Approve</button>
</div></form></main></body></html>
""")

# The consent page must not be framed (clickjacking) or cached, and it
# needs no script. ``form-action`` is left unset because browsers apply
# it to the redirect that follows the form POST, which goes to the
# client's own host.
_CONSENT_PAGE_HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
}


def _org_field(orgs: dict[str, str]) -> tuple[str, str]:
    """The consent page's organization text and form field: a picker
    for a user in more than one organization."""
    if not orgs:
        return '', ''
    if len(orgs) == 1:
        slug, name = next(iter(orgs.items()))
        return (
            f' in the <strong>{html.escape(name)}</strong> organization',
            '<input type="hidden" name="org_slug" '
            f'value="{html.escape(slug)}">',
        )
    options = ''.join(
        f'<option value="{html.escape(slug)}">{html.escape(name)}</option>'
        for slug, name in orgs.items()
    )
    return (
        ', in the organization that you pick',
        '<label class="label" for="org_slug">Organization</label>'
        f'<select id="org_slug" name="org_slug">{options}</select>',
    )


async def _user_orgs(db: graph.Graph, email: str) -> dict[str, str]:
    """The name of each organization of the user by slug, in name
    order."""
    names = {
        str(m['organization_slug']): str(
            m['organization_name'] or m['organization_slug']
        )
        for m in await users._load_user_memberships(db, email)  # pyright: ignore[reportPrivateUsage]
    }
    return dict(sorted(names.items(), key=lambda item: item[1].lower()))


def _consent_page(
    client: models.OAuthClient,
    pending: authorization_codes.ConsentPayload,
    consent_token: str,
    orgs: dict[str, str],
) -> fastapi.responses.HTMLResponse:
    """Render the page that asks the user to approve *client* and pick
    the organization that the token works in."""
    org_scope, org_field = _org_field(orgs)
    body = _CONSENT_PAGE.substitute(
        client_name=html.escape(client.client_name or 'an unnamed client'),
        redirect_host=html.escape(
            oauth_clients.display_host(pending['redirect_uri'])
        ),
        principal=html.escape(pending['principal_id']),
        consent_token=html.escape(consent_token),
        org_scope=org_scope,
        org_field=org_field,
    )
    return fastapi.responses.HTMLResponse(body, headers=_CONSENT_PAGE_HEADERS)


@auth_router.get('/authorize')
@rate_limit.limiter.limit('20/minute')  # type: ignore[untyped-decorator]
async def authorize(
    request: fastapi.Request,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    response_type: str = fastapi.Query(default=''),
    client_id: str = fastapi.Query(default=''),
    redirect_uri: str = fastapi.Query(default=''),
    code_challenge: str = fastapi.Query(default=''),
    code_challenge_method: str = fastapi.Query(default=''),
    scope: str | None = fastapi.Query(default=None),
    state: str | None = fastapi.Query(default=None),
) -> fastapi.responses.Response:
    """OAuth2 authorization endpoint (authorization_code + PKCE).

    Validates the client and redirect URI and requires an authenticated
    Imbi user (bouncing through the SPA login if absent). Unless the user
    already approved this client and redirect URI, it then shows a
    consent page; the code is issued only after the user approves (see
    :func:`authorize_consent`). The Imbi login may itself delegate to an
    upstream IdP — that is transparent here; only the resulting Imbi
    session matters.
    """
    client = (
        await oauth_clients.get_client(db, client_id) if client_id else None
    )
    if client is None:
        raise fastapi.HTTPException(
            status_code=400, detail='Unknown client_id'
        )
    # Clients registered before userinfo was refused can still hold such
    # a URI, so check it again here.
    if redirect_uri not in client.redirect_uris or (
        not oauth_clients.is_valid_redirect_uri(redirect_uri)
    ):
        raise fastapi.HTTPException(
            status_code=400,
            detail='redirect_uri not registered for this client',
        )

    # redirect_uri is trusted from here, so protocol errors are reported
    # back to it (RFC 6749 §4.1.2.1) rather than surfaced to the user.
    if response_type != 'code':
        return _redirect_to_client(
            redirect_uri, {'error': 'unsupported_response_type'}, state
        )
    if code_challenge_method != 'S256' or not code_challenge:
        return _redirect_to_client(
            redirect_uri, {'error': 'invalid_request'}, state
        )

    principal = _authorize_request_principal(request)
    if principal is None:
        # Not logged in to Imbi: bounce through the SPA login and return
        # here via a full-page navigation so the access cookie is sent.
        return fastapi.responses.RedirectResponse(
            url=_login_redirect_url(request, _public_authorize_url(request)),
            status_code=302,
        )

    if valkey_client is None:
        raise fastapi.HTTPException(
            status_code=503, detail='Authorization code store unavailable'
        )
    pending: authorization_codes.ConsentPayload = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'code_challenge': code_challenge,
        'principal_id': principal,
        'scope': scope,
        'state': state,
    }
    orgs = await _user_orgs(db, principal)
    remembered = await authorization_codes.consented_org(
        valkey_client, pending
    )
    # A remembered approval applies while the user is still in its
    # organization. A user in no organization sees the page each time.
    if remembered in orgs:
        return await _issue_code_redirect(valkey_client, pending, remembered)
    consent_token = await authorization_codes.issue_consent_token(
        valkey_client, pending
    )
    return _consent_page(client, pending, consent_token, orgs)


@auth_router.post('/authorize')
@rate_limit.limiter.limit('20/minute')  # type: ignore[untyped-decorator]
async def authorize_consent(
    request: fastapi.Request,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    consent_token: typing.Annotated[str, fastapi.Form()] = '',
    decision: typing.Annotated[str, fastapi.Form()] = '',
    org_slug: typing.Annotated[str, fastapi.Form()] = '',
) -> fastapi.responses.RedirectResponse:
    """Apply the user's Approve or Deny answer from the consent page.

    The consent token is single use, expires quickly, and is bound to the
    user who saw the page and to the exact authorization request. The
    access cookie is ``SameSite=Strict``, so a cross-site POST has no
    user and fails here even with a token.
    """
    if valkey_client is None:
        raise fastapi.HTTPException(
            status_code=503, detail='Authorization code store unavailable'
        )
    pending = await authorization_codes.consume_consent_token(
        valkey_client, consent_token
    )
    principal = _authorize_request_principal(request)
    if (
        pending is None
        or principal is None
        or principal != pending['principal_id']
    ):
        raise fastapi.HTTPException(
            status_code=400, detail='Invalid or expired consent request'
        )
    if decision != 'approve':
        LOGGER.info(
            'User %s denied OAuth client %s',
            _redact_email(principal),
            pending['client_id'],
        )
        return _redirect_to_client(
            pending['redirect_uri'],
            {'error': 'access_denied'},
            pending['state'],
        )
    orgs = await _user_orgs(db, principal)
    if (orgs or org_slug) and org_slug not in orgs:
        # The user must pick one of their own organizations.
        raise fastapi.HTTPException(
            status_code=400, detail='Invalid or expired consent request'
        )
    if org_slug:
        await authorization_codes.remember_consent(
            valkey_client, pending, org_slug
        )
    return await _issue_code_redirect(valkey_client, pending, org_slug or None)


def _reject_registration(
    body: models.OAuthClientRegistrationRequest, detail: str
) -> fastapi.HTTPException:
    """Log and build the 400 for a rejected client registration.

    A rejected DCR is otherwise invisible in the access log (only the
    bare ``POST /auth/register 400`` line survives), which makes it very
    hard to see why a remote MCP client -- e.g. Claude's connector --
    cannot complete OAuth login. The request carries only public client
    metadata (no secrets), so logging it is safe.
    """
    LOGGER.warning(
        'Rejecting OAuth client registration (%s): client_name=%r '
        'redirect_uris=%r grant_types=%r response_types=%r '
        'token_endpoint_auth_method=%r',
        detail,
        body.client_name,
        body.redirect_uris,
        body.grant_types,
        body.response_types,
        body.token_endpoint_auth_method,
    )
    return fastapi.HTTPException(status_code=400, detail=detail)


@auth_router.post(
    '/register',
    response_model=models.OAuthClientRegistrationResponse,
    status_code=201,
)
@rate_limit.limiter.limit('10/minute')  # type: ignore[untyped-decorator]
async def register_oauth_client(
    request: fastapi.Request,
    db: graph.Pool,
    body: models.OAuthClientRegistrationRequest,
) -> models.OAuthClientRegistrationResponse:
    """Dynamic Client Registration (RFC 7591) for public OAuth clients."""
    auth_settings = settings.get_auth_settings()
    if not auth_settings.dcr_enabled:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Dynamic client registration is disabled',
        )
    if not body.redirect_uris:
        raise _reject_registration(body, 'redirect_uris is required')
    for uri in body.redirect_uris:
        if not oauth_clients.is_valid_redirect_uri(uri):
            raise _reject_registration(body, f'Invalid redirect_uri: {uri}')
    # A public client only needs the authorization-code grant; requesting
    # refresh_token is optional (RFC 7591 clients need not ask for it, and
    # many -- including Claude's connector -- register authorization_code
    # alone). Grants beyond these two (e.g. client_credentials) are for
    # confidential service accounts, which are provisioned out-of-band
    # rather than via DCR.
    if 'authorization_code' not in body.grant_types:
        raise _reject_registration(
            body, 'The authorization_code grant type is required'
        )
    if set(body.grant_types) - {'authorization_code', 'refresh_token'}:
        raise _reject_registration(
            body,
            'Only the authorization_code and refresh_token grant types '
            'are supported',
        )
    if set(body.response_types) != {'code'}:
        raise _reject_registration(
            body, "Only response_types=['code'] is supported"
        )
    if body.token_endpoint_auth_method != 'none':
        raise _reject_registration(
            body,
            'Only public clients '
            '(token_endpoint_auth_method=none) are supported',
        )
    client = await oauth_clients.register_client(
        db,
        redirect_uris=body.redirect_uris,
        client_name=body.client_name,
        grant_types=body.grant_types,
        response_types=body.response_types,
        token_endpoint_auth_method=body.token_endpoint_auth_method,
        scope=body.scope,
    )
    return models.OAuthClientRegistrationResponse(
        client_id=client.client_id,
        client_name=client.client_name,
        redirect_uris=client.redirect_uris,
        grant_types=client.grant_types,
        response_types=client.response_types,
        token_endpoint_auth_method=client.token_endpoint_auth_method,
        scope=client.scope,
        client_id_issued_at=int(client.created_at.timestamp()),
    )


class PasswordResetConfirm(pydantic.BaseModel):
    token: str = pydantic.Field(min_length=1)
    password: str

    @pydantic.field_validator('password')
    @classmethod
    def _policy(cls, value: str) -> str:
        return domain_models.validate_password_policy(value)


_FIND_RESET_TOKEN: typing.LiteralString = """
MATCH (t:PasswordResetToken {{token: {token}}})
WHERE NOT coalesce(t.used, false)
RETURN t.expires_at AS expires_at
"""

#: Mark the token used and set the password, in one statement: both
#: change or neither does, and two requests with one token cannot both
#: use it.
_CLAIM_AND_SET_PASSWORD: typing.LiteralString = """
MATCH (t:PasswordResetToken {{token: {token}}})
WHERE NOT coalesce(t.used, false)
MATCH (u:User {{email: t.email}})
WHERE coalesce(u.is_active, true)
  AND NOT coalesce(u.is_service_account, false)
SET t.used = true, t.used_at = {now}, u.password_hash = {password_hash}
RETURN u.email AS email
"""


@auth_router.post('/password-reset/confirm', status_code=204)
@rate_limit.limiter.limit('10/minute')  # type: ignore[untyped-decorator]
async def confirm_password_reset(
    request: fastapi.Request,
    db: graph.Pool,
    body: PasswordResetConfirm,
) -> None:
    """Set a password with the token of a password reset email.

    A token works once and expires (24 hours by default). The new
    password must agree with the password policy.

    Raises:
        400: The token is unknown, used, or expired, or its user cannot
            have a password. All cases give the same response.
        422: The password does not agree with the password policy.

    """
    invalid = fastapi.HTTPException(
        status_code=400, detail='The reset link is not valid or has expired'
    )
    token = password_auth.reset_token_hash(body.token)
    records = await db.execute(
        _FIND_RESET_TOKEN, {'token': token}, ['expires_at']
    )
    if not records:
        raise invalid
    expires_at = datetime.datetime.fromisoformat(
        str(graph.parse_agtype(records[0]['expires_at']))
    )
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.UTC)
    password_hash = await asyncio.to_thread(
        password_auth.hash_password, body.password
    )
    # Read the time after the hash, immediately before the claim, so a
    # token that expires during the lookup or the hash is refused.
    now = datetime.datetime.now(datetime.UTC)
    if expires_at <= now:
        raise invalid
    if not await db.execute(
        _CLAIM_AND_SET_PASSWORD,
        {
            'token': token,
            'now': now.isoformat(),
            'password_hash': password_hash,
        },
        ['email'],
    ):
        raise invalid


# Set the new hash only while the stored hash is the one that login
# checked. A password change or reset that came after the check stays.
_REHASH_PASSWORD: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
WHERE u.password_hash = {old}
SET u.password_hash = {new}
"""


async def _record_login(
    db: graph.Graph,
    user: models.User,
    issued_at: datetime.datetime,
    avatar_url: pydantic.HttpUrl | None = None,
) -> None:
    """Set ``last_login``, and ``avatar_url`` when one is given.

    Do not write the full ``user`` back: it is the copy that the login
    read at its start. A deactivation, password reset, or role change
    that came after that read would go back to the old values (SEC-2).
    For the same reason, give ``avatar_url`` only when it is a new
    value from the login provider, not the value that the read got.
    """
    query: typing.LiteralString = (
        'MATCH (u:User {{email: {email}}}) SET u.last_login = {last_login}'
    )
    params: dict[str, typing.Any] = {
        'email': user.email,
        'last_login': issued_at.isoformat(),
    }
    if avatar_url is not None:
        query += ', u.avatar_url = {avatar_url}'
        params['avatar_url'] = str(avatar_url)
    await db.execute(query, params)


@auth_router.post('/login', response_model=auth_models.TokenResponse)
@rate_limit.limiter.limit(  # type: ignore[untyped-decorator]
    lambda: settings.get_auth_settings().rate_limit_login
)
async def login(
    request: fastapi.Request,
    response: fastapi.Response,
    db: graph.Pool,
    email: typing.Annotated[pydantic.EmailStr, fastapi.Body()],
    password: typing.Annotated[str, fastapi.Body()],
    mfa_code: typing.Annotated[str | None, fastapi.Body()] = None,
) -> auth_models.TokenResponse:
    """Login with email and password (Phase 5: with optional MFA).

    Phase 5 adds MFA support. If the user has MFA enabled, they must
    provide a valid TOTP code or backup code via the mfa_code parameter.

    Args:
        email: User email address
        password: User password
        mfa_code: Optional MFA code (6-digit TOTP or backup code)

    Returns:
        JWT tokens (access and refresh)

    Raises:
        HTTPException: 401 if credentials are invalid or MFA code
            required. Returns X-MFA-Required: true header if MFA
            is required.

    """
    # Fetch user from database
    results = await db.match(models.User, {'email': email})
    user = results[0] if results else None

    # Always run Argon2 verification — against the real hash if the user
    # is eligible for password login, otherwise against a fixed dummy
    # hash. This collapses every failure mode (local auth disabled,
    # unknown email, inactive, service-account, OAuth-only, wrong
    # password) to the same generic 401 with constant timing, eliminating
    # the user-enumeration oracle.
    local_config = await local_auth.get_config(db)
    eligible = bool(
        local_config.enabled
        and user
        and user.is_active
        and not user.is_service_account
        and user.password_hash
    )
    hash_to_check = (
        user.password_hash
        if eligible and user is not None and user.password_hash
        else _DUMMY_PASSWORD_HASH
    )
    password_valid = await asyncio.to_thread(
        password_auth.verify_password, password, hash_to_check
    )

    if not eligible or not password_valid or user is None:
        LOGGER.warning('Login failed for email %s', _redact_email(email))
        raise fastapi.HTTPException(
            status_code=401,
            detail='Invalid credentials',
        )

    user_hash = typing.cast(str, user.password_hash)

    # Check if password needs rehashing
    if await asyncio.to_thread(password_auth.needs_rehash, user_hash):
        new_hash = await asyncio.to_thread(
            password_auth.hash_password, password
        )
        await db.execute(
            _REHASH_PASSWORD,
            {'email': user.email, 'old': user_hash, 'new': new_hash},
        )
        LOGGER.info('Rehashed password for user %s', _redact_email(user.email))

    # Phase 5: Check if MFA is enabled
    totp_data = await fetch_totp_secret(db, user.email)

    if totp_data and totp_data.get('enabled', False):
        # MFA is enabled - code is required
        if not mfa_code:
            raise fastapi.HTTPException(
                status_code=401,
                detail='MFA code required',
                headers={'X-MFA-Required': 'true'},
            )

        auth_settings = settings.get_auth_settings()
        invalid_code = fastapi.HTTPException(
            status_code=401,
            detail='Invalid MFA code',
        )
        step, matched_backup_hash = await verify_totp_code(
            totp_data,
            mfa_code,
            period=auth_settings.mfa_totp_period,
            digits=auth_settings.mfa_totp_digits,
        )
        if step is not None:
            if not await claim_totp_step(
                db, user.email, totp_data.get('id'), step
            ):
                LOGGER.warning(
                    'MFA TOTP code already used for user %s',
                    _redact_email(user.email),
                )
                raise invalid_code
            LOGGER.info(
                'MFA verified via TOTP for user %s',
                _redact_email(user.email),
            )
        elif matched_backup_hash is not None:
            # Backup-code path: atomically remove the used code. The
            # ``WHERE {used_hash} IN t.backup_codes`` guard + list
            # comprehension is the H6 race fix -- if a parallel login
            # already consumed this hash the SET never fires; the empty
            # result is detected and we fail closed with a 401 (a
            # submitted code matches at most one hash, so there is no
            # other code to fall through to).
            update_q2: typing.LiteralString = """
            MATCH (u:User {{email: {email}}})
                  <-[:MFA_FOR]-(t:TOTPSecret)
            WHERE {used_hash} IN t.backup_codes
            SET t.backup_codes =
                [c IN t.backup_codes WHERE c <> {used_hash}]
            RETURN size(t.backup_codes) AS remaining
            """
            update_records = await db.execute(
                update_q2,
                {'email': user.email, 'used_hash': matched_backup_hash},
                columns=['remaining'],
            )
            if not update_records:
                LOGGER.warning(
                    'MFA backup code already consumed for user %s (race)',
                    _redact_email(user.email),
                )
                raise invalid_code
            LOGGER.info(
                'MFA verified via backup code for user %s',
                _redact_email(user.email),
            )
        else:
            raise invalid_code

    # Create tokens
    auth_settings = settings.get_auth_settings()
    access_token, refresh_token, meta = await tokens.issue_token_pair(
        db,
        principal_type='user',
        principal_id=user.email,
        auth_settings=auth_settings,
    )

    await _record_login(db, user, meta['issued_at'])

    LOGGER.info('User %s logged in successfully', _redact_email(user.email))

    _set_refresh_cookie(response, refresh_token)
    _set_access_cookie(response, access_token)
    return auth_models.TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=auth_settings.access_token_expire_seconds,
    )


_REFRESH_RACE_WINDOW = datetime.timedelta(seconds=10)


async def _handle_refresh_reuse(
    db: graph.Graph, *, jti: str, revoked_at_iso: str
) -> None:
    """Detect and respond to refresh-token reuse.

    Called from the refresh handler when the atomic ``MATCH ... WHERE
    revoked = false ... SET revoked = true`` returned no rows. Two
    cases:

    1. The token doesn't exist — forged or expired-and-pruned jti.
       Nothing to revoke; log and return.
    2. The token exists with ``revoked = true`` — canonical
       refresh-reuse signal. Revoke every un-revoked
       ``TokenMetadata`` sharing the same ``family_id`` so an
       attacker who already rotated tokens is logged out alongside
       the victim.
    """
    lookup: typing.LiteralString = (
        'MATCH (n:TokenMetadata {{jti: {jti}}}) '
        'RETURN n.revoked AS revoked, n.family_id AS family_id, '
        'n.revoked_at AS revoked_at'
    )
    rows = await db.execute(
        lookup, {'jti': jti}, columns=['revoked', 'family_id', 'revoked_at']
    )
    if not rows:
        LOGGER.warning('Token refresh failed: token not found (jti=%s)', jti)
        return
    revoked_val = graph.parse_agtype(rows[0].get('revoked'))
    family_id_val = graph.parse_agtype(rows[0].get('family_id'))
    if not revoked_val:
        # Lost the race for some non-revoked reason (e.g. wrong
        # token_type). Caller already logs; no cascade to fire.
        return
    if not isinstance(family_id_val, str) or not family_id_val:
        # Legacy token issued before family_id existed. Without a
        # family we can't trace the chain — log the reuse but skip
        # the cascade so we never accidentally revoke unrelated
        # tokens.
        LOGGER.error(
            'Refresh-token reuse detected for legacy token (no '
            'family_id, jti=%s)',
            jti,
        )
        return
    cascade: typing.LiteralString = (
        'MATCH (t:TokenMetadata {{family_id: {family_id}}}) '
        'WHERE t.revoked = false '
        'SET t.revoked = true, t.revoked_at = {revoked_at} '
        'RETURN count(t) AS revoked_count'
    )
    # AGE sporadically raises "Entity failed to be updated" on this
    # multi-row SET even when the entities exist -- transient write
    # concurrency that clears on retry. Wrap the cascade in a short
    # bounded retry loop so a leaked-token cascade isn't dropped.
    cascade_rows: list[dict[str, typing.Any]] = []
    for attempt in range(3):
        try:
            cascade_rows = await db.execute(
                cascade,
                {'family_id': family_id_val, 'revoked_at': revoked_at_iso},
                columns=['revoked_count'],
            )
            break
        except psycopg.errors.InternalError as e:
            if 'Entity failed to be updated' not in str(e) or attempt == 2:
                raise
            LOGGER.warning(
                'AGE cascade-revoke retry %d/3 for family %r: %s',
                attempt + 1,
                family_id_val,
                e,
            )
            await asyncio.sleep(0.05 * (attempt + 1))
    cascaded = 0
    if cascade_rows:
        raw = graph.parse_agtype(cascade_rows[0].get('revoked_count'))
        cascaded = int(raw or 0)
    if cascaded:
        # The caller raises 401, so no router dependency publishes.
        await events.publish_permissions()
    # Zero siblings means the family was already revoked. A token that
    # was revoked only seconds ago is usually two tabs that sent the
    # same cookie at once (each rotation creates its pair before the
    # revoke, so siblings exist then), or a logout during the refresh:
    # not a leaked token, so not an error.
    revoked_at_raw = graph.parse_agtype(rows[0].get('revoked_at'))
    recent = (
        isinstance(revoked_at_raw, str)
        and (
            datetime.datetime.fromisoformat(revoked_at_iso)
            - datetime.datetime.fromisoformat(revoked_at_raw)
        )
        < _REFRESH_RACE_WINDOW
    )
    LOGGER.log(
        logging.ERROR if cascaded and not recent else logging.WARNING,
        'Refresh-token reuse detected (jti=%s, family_id=%s); '
        'revoked %d sibling tokens',
        jti,
        family_id_val,
        cascaded,
    )


_LIVE_REFRESH_FAMILY: typing.LiteralString = (
    'MATCH (n:TokenMetadata {{jti: {jti}}}) '
    "WHERE n.revoked = false AND n.token_type = 'refresh' "
    'RETURN n.family_id AS family_id'
)
_REVOKE_REFRESH: typing.LiteralString = (
    'MATCH (n:TokenMetadata {{jti: {jti}}}) '
    "WHERE n.revoked = false AND n.token_type = 'refresh' "
    'SET n.revoked = true, n.revoked_at = {revoked_at} '
    'RETURN n.jti AS jti'
)


async def _reject_refresh(
    db: graph.Graph, jti: str, revoked_at_iso: str
) -> typing.NoReturn:
    """Refuse a refresh token that is unknown, revoked, or not a refresh
    token.

    If it exists and was already revoked, that is refresh-token reuse,
    the canonical signal of a leaked/stolen refresh: revoke every
    un-revoked token in the same family, so an attacker who already
    rotated tokens is logged out alongside the victim.
    """
    await _handle_refresh_reuse(db, jti=jti, revoked_at_iso=revoked_at_iso)
    raise fastapi.HTTPException(
        status_code=401,
        detail='Refresh token has been revoked',
    )


async def _rotate_refresh_token(
    db: graph.Graph,
    token_str: str,
    auth_settings: settings.Auth,
) -> tuple[str, str]:
    """Validate a refresh token and mint a rotated access+refresh pair.

    Shared by the cookie-based ``/auth/token/refresh`` endpoint and the
    ``refresh_token`` grant of ``/auth/token``. The presented refresh
    token is revoked atomically; reuse of an already-revoked token
    revokes the whole family. Returns ``(access_token,
    new_refresh_token)``.

    Raises:
        fastapi.HTTPException: 401 if the token is invalid, expired, the
            wrong type, or has been revoked/reused.
    """
    try:
        payload = core.verify_token(token_str, auth_settings)
    except jwt.ExpiredSignatureError as err:
        LOGGER.warning('Token refresh failed: token expired')
        raise fastapi.HTTPException(
            status_code=401, detail='Refresh token expired'
        ) from err
    except jwt.InvalidTokenError as err:
        LOGGER.warning('Token refresh failed: invalid token - %s', err)
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid refresh token'
        ) from err

    if payload.get('type') != 'refresh':
        LOGGER.warning('Token refresh failed: wrong token type')
        raise fastapi.HTTPException(
            status_code=401, detail='Invalid token type'
        )

    # Read the family_id of the presented token for the rotated pair.
    # The revoke of the presented token comes after the new pair
    # exists (see below), so this read is not the guard.
    revoked_at_iso = datetime.datetime.now(datetime.UTC).isoformat()
    family_records = await db.execute(
        _LIVE_REFRESH_FAMILY, {'jti': payload['jti']}, columns=['family_id']
    )
    if not family_records:
        await _reject_refresh(db, payload['jti'], revoked_at_iso)
    family_id_raw = graph.parse_agtype(family_records[0].get('family_id'))
    parent_family_id = (
        family_id_raw if isinstance(family_id_raw, str) else None
    )

    # Resolve principal (user or service account)
    subject = payload['sub']
    auth_method = payload.get('auth_method')
    principal_type: tokens.PrincipalType
    extra_claims: dict[str, typing.Any] | None = None

    if auth_method == 'client_credentials':
        sa_results = await db.match(models.ServiceAccount, {'slug': subject})
        sa = sa_results[0] if sa_results else None
        if not sa or not sa.is_active:
            LOGGER.warning(
                'Token refresh failed: service account '
                'not found or inactive (%s)',
                subject,
            )
            raise fastapi.HTTPException(
                status_code=401,
                detail='Service account not found or inactive',
            )
        principal_type = 'service_account'
        principal_id = sa.slug
        extra_claims = {'auth_method': 'client_credentials'}
        # Keep the scopes of the first token. Without them, the rotated
        # token gets every permission of the account's roles.
        if payload.get('scope'):
            extra_claims['scope'] = payload['scope']
    else:
        user_results = await db.match(models.User, {'email': subject})
        user = user_results[0] if user_results else None
        if not user or not user.is_active:
            LOGGER.warning(
                'Token refresh failed: user not found or inactive (%s)',
                subject,
            )
            raise fastapi.HTTPException(
                status_code=401,
                detail='User not found or inactive',
            )
        principal_type = 'user'
        principal_id = user.email
        # A token that works in one organization stays so (ADR 0035),
        # while the user is still a member of it.
        extra_claims = {}
        if payload.get('auth_method'):
            extra_claims['auth_method'] = payload['auth_method']
        if payload.get('org_slug'):
            org_slug = str(payload['org_slug'])
            if org_slug not in await _user_orgs(db, user.email):
                raise fastapi.HTTPException(
                    status_code=401,
                    detail='User left the organization of the token',
                )
            extra_claims['org_slug'] = org_slug

    # Mint rotated access+refresh pair, inheriting the parent's
    # family_id so a future reuse of any token in this chain can be
    # detected and the whole chain revoked.
    access_token, new_refresh_token, meta = await tokens.issue_token_pair(
        db,
        principal_type=principal_type,
        principal_id=principal_id,
        auth_settings=auth_settings,
        extra_claims=extra_claims,
        family_id=parent_family_id,
    )

    # Revoke the presented token only now, after its successor exists.
    # A logout of all sessions, or a reuse cascade, that runs during
    # the rotation then finds the successor and revokes it too: either
    # it revokes the presented token first, so this statement matches
    # nothing, or it comes after and sees the new pair (SEC-5).
    # Matching on ``revoked = false`` in the same statement as the SET
    # also makes sure that of 2 refreshes with the same token, only 1
    # matches.
    if not await db.execute(
        _REVOKE_REFRESH,
        {'jti': payload['jti'], 'revoked_at': revoked_at_iso},
        columns=['jti'],
    ):
        if parent_family_id is None:
            # A legacy token: the family revoke below cannot find the
            # new pair, so revoke it here.
            await db.execute(
                'MATCH (t:TokenMetadata) WHERE t.jti IN {jtis} '
                'SET t.revoked = true, t.revoked_at = {revoked_at}',
                {
                    'jtis': [meta['access_jti'], meta['refresh_jti']],
                    'revoked_at': revoked_at_iso,
                },
            )
        await _reject_refresh(db, payload['jti'], revoked_at_iso)

    LOGGER.info(
        'Token refreshed for %s (rotated refresh token)',
        principal_id,
    )
    return access_token, new_refresh_token


@auth_router.post('/token/refresh', response_model=auth_models.TokenResponse)
@rate_limit.limiter.shared_limit(  # type: ignore[untyped-decorator]
    _refresh_limit, scope=_REFRESH_LIMIT_SCOPE
)
async def refresh_token(
    request: fastapi.Request,
    response: fastapi.Response,
    db: graph.Pool,
    refresh_request: auth_models.TokenRefreshRequest | None = None,
) -> auth_models.TokenResponse:
    """Refresh access token and rotate refresh token (Phase 5).

    Phase 5 implements token rotation: the old refresh token is
    revoked and a new refresh token is issued alongside the new
    access token. This prevents refresh token reuse attacks.

    Args:
        refresh_request: Refresh token
        request: FastAPI request object

    Returns:
        New JWT access token and NEW refresh token (rotated)

    Raises:
        HTTPException: 401 if refresh token is invalid or revoked

    """
    auth_settings = settings.get_auth_settings()

    # The browser flow sends the refresh token as an HttpOnly cookie (C2);
    # programmatic clients (e.g. the /auth/token grant) may still send it
    # in the request body. Prefer the cookie, fall back to the body.
    token_str = request.cookies.get(_REFRESH_COOKIE) or (
        refresh_request.refresh_token if refresh_request else None
    )
    if not token_str:
        raise fastapi.HTTPException(
            status_code=401, detail='Missing refresh token'
        )

    access_token, new_refresh_token = await _rotate_refresh_token(
        db, token_str, auth_settings
    )

    _set_refresh_cookie(response, new_refresh_token)
    _set_access_cookie(response, access_token)
    return auth_models.TokenResponse(
        access_token=access_token,
        refresh_token=new_refresh_token,  # Phase 5: Return NEW
        expires_in=auth_settings.access_token_expire_seconds,
    )


@auth_router.post(
    '/logout',
    status_code=204,
    dependencies=[fastapi.Depends(realtime.publishes_permissions)],
)
@rate_limit.limiter.limit('30/minute')  # type: ignore[untyped-decorator]
async def logout(
    request: fastapi.Request,
    response: fastapi.Response,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
    revoke_all_sessions: bool = fastapi.Query(default=False),
) -> None:
    """Logout and revoke current token and session (Phase 5).

    Args:
        auth: Current authenticated user context
        revoke_all_sessions: If True, revoke all user tokens and
            delete all sessions. If False, revoke only current
            token and associated refresh token.

    """
    now_str = datetime.datetime.now(datetime.UTC).isoformat()

    # Clear the browser refresh + access cookies regardless of revoke scope.
    _clear_refresh_cookie(response)
    _clear_access_cookie(response)

    # Revoke current access token
    query: typing.LiteralString = """
    MATCH (t:TokenMetadata {{jti: {jti}}})
    SET t.revoked = true, t.revoked_at = {now}
    """
    await db.execute(
        query,
        {'jti': auth.session_id, 'now': now_str},
    )

    if revoke_all_sessions:
        if auth.service_account:
            # Revoke all service account tokens
            revoke_q: typing.LiteralString = """
            MATCH (s:ServiceAccount {{slug: {slug}}})
                  <-[:ISSUED_TO]-(t:TokenMetadata)
            WHERE t.revoked = false
            SET t.revoked = true,
                t.revoked_at = {now}
            """
            await db.execute(
                revoke_q,
                {
                    'slug': auth.service_account.slug,
                    'now': now_str,
                },
            )
        elif auth.user:
            # Revoke all user tokens
            revoke_q2: typing.LiteralString = """
            MATCH (u:User {{email: {email}}})
                  <-[:ISSUED_TO]-(t:TokenMetadata)
            WHERE t.revoked = false
            SET t.revoked = true,
                t.revoked_at = {now}
            """
            await db.execute(
                revoke_q2,
                {
                    'email': auth.user.email,
                    'now': now_str,
                },
            )

            # Delete all sessions
            del_q: typing.LiteralString = """
            MATCH (u:User {{email: {email}}})
                  <-[:SESSION_FOR]-(s:Session)
            DETACH DELETE s
            """
            await db.execute(
                del_q,
                {'email': auth.user.email},
            )
    else:
        # Revoke only associated refresh token
        issued_q: typing.LiteralString = """
        MATCH (t:TokenMetadata {{jti: {jti}}})
        RETURN t.issued_at as issued_at
        """
        records = await db.execute(
            issued_q,
            {'jti': auth.session_id},
            ['issued_at'],
        )

        if records:
            issued_at = graph.parse_agtype(records[0]['issued_at'])
            # Use generic ISSUED_TO traversal
            revoke_query: typing.LiteralString = """
            MATCH (t:TokenMetadata {{jti: {jti}}})
                  -[:ISSUED_TO]->(principal)
            MATCH (principal)
                  <-[:ISSUED_TO]-(rt:TokenMetadata)
            WHERE rt.token_type = 'refresh'
              AND rt.revoked = false
              AND rt.issued_at = {issued_at}
            SET rt.revoked = true,
                rt.revoked_at = {now}
            """
            await db.execute(
                revoke_query,
                {
                    'jti': auth.session_id,
                    'issued_at': issued_at,
                    'now': now_str,
                },
            )

    LOGGER.info(
        '%s logged out (revoke_all=%s)',
        auth.principal_name,
        revoke_all_sessions,
    )


@auth_router.get('/oauth/{provider}')
@rate_limit.limiter.limit(  # type: ignore[untyped-decorator]
    lambda: settings.get_auth_settings().rate_limit_oauth_init
)
async def oauth_login(
    request: fastapi.Request,
    db: graph.Pool,
    provider: str,
    redirect_uri: str = fastapi.Query(default='/dashboard'),
) -> fastapi.responses.RedirectResponse:
    """Initiate OAuth login flow.

    Every login provider is now a login-capable ``Integration`` whose
    plugin implements the ``identity`` capability; the authorization
    URL and token exchange are owned entirely by that plugin's
    handler via :mod:`imbi.api.identity.flows`.

    Args:
        provider: Login-Integration slug
        redirect_uri: Where to redirect after successful auth

    Returns:
        Redirect to the provider's authorization page

    Raises:
        HTTPException: 404 if provider not enabled or invalid, 503 if
            its plugin isn't loaded

    """
    # Provider is an arbitrary slug. Resolve via login_providers.
    app = await login_providers.get_login_app(db, provider)
    if app is None or app.status != 'active':
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Invalid provider: {provider}',
        )

    # Enforce the redirect-URI allow-list before it is signed into the
    # OAuth state: the callback delivers tokens to this destination, so an
    # off-origin value would exfiltrate them (C2). The SPA sends an
    # absolute same-origin callback (``window.location.origin/auth/callback``)
    # and UI+API share a host behind the ingress, so the API's own public
    # origin must be trusted alongside any configured CORS origins.
    server_config = settings.get_server_config()
    allowed_origins = list(server_config.cors_allowed_origins)
    own = urlparse.urlparse(server_config.public_base_url)
    if own.scheme and own.netloc:
        allowed_origins.append(f'{own.scheme}://{own.netloc}')
    # On a multi-host deployment the SPA's same-origin callback is on the
    # host this request reached, not public_base_url's, so trust that
    # origin too (it is validated against the configured trusted set).
    request_base = _request_urls.public_base_url_for_request(request)
    request_own = _request_urls.request_origin(request)
    if request_own is not None:
        allowed_origins.append(request_own)
    if not _is_safe_redirect_uri(redirect_uri, allowed_origins):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Invalid redirect_uri',
        )

    callback_url = settings.oauth_callback_url(provider, base_url=request_base)
    try:
        url, _state, _polling = await identity_flows.start_flow(
            db,
            integration_id=app.integration_id,
            redirect_uri=callback_url,
            actor_user_id=None,
            return_to=redirect_uri,
            intent='login',
        )
    except plugin_errors.PluginNotFoundError as exc:
        raise fastapi.HTTPException(
            status_code=503,
            detail=f'Login provider {provider!r} not loaded',
        ) from exc
    LOGGER.info(
        'Login flow initiated for provider %s (integration_id=%s)',
        provider,
        app.integration_id,
    )
    return fastapi.responses.RedirectResponse(url=url)


@auth_router.get('/oauth/{provider}/callback')
@rate_limit.limiter.limit('10/minute')  # type: ignore[untyped-decorator]
async def oauth_callback(
    request: fastapi.Request,
    db: graph.Pool,
    provider: str,
    valkey_client: OptionalValkeyClient,
    code: str | None = fastapi.Query(default=None),
    state: str | None = fastapi.Query(default=None),
    error: str | None = fastapi.Query(default=None),
    error_description: str | None = fastapi.Query(default=None),
) -> fastapi.responses.RedirectResponse:
    """Handle OAuth provider callback.

    After user authorizes on OAuth provider, they're redirected
    here with an authorization code. We exchange it for tokens
    and create/login user.

    Args:
        provider: OAuth provider
        code: Authorization code from provider
        state: State parameter for CSRF protection
        error: Error code if auth failed
        error_description: Human-readable error description

    Returns:
        Redirect to frontend with token or error

    """
    auth_settings = settings.get_auth_settings()

    # Handle OAuth errors
    if error:
        LOGGER.warning(
            'OAuth callback error: %s - %s',
            error,
            error_description,
        )
        return fastapi.responses.RedirectResponse(
            url=f'/auth/callback?error={error}'
        )

    try:
        # Validate required parameters
        if not code or not state:
            raise ValueError('Missing required parameters: code and state')
        return await _login_callback(
            db,
            provider,
            code,
            state,
            auth_settings,
            valkey_client,
        )
    except (
        ValueError,
        KeyError,
        jwt.InvalidTokenError,
        fastapi.HTTPException,
        # complete_login_flow raises RuntimeError when the Valkey replay-
        # protection backend is unavailable; surface that as the normal
        # auth-failed redirect so a missing dependency doesn't return a
        # bare 500.
        RuntimeError,
    ) as err:
        LOGGER.exception('OAuth callback failed: %s', err)
        return fastapi.responses.RedirectResponse(
            url='/auth/callback?error=authentication_failed'
        )


def _refresh_avatar(
    user: models.User, avatar_url: str | None
) -> pydantic.HttpUrl | None:
    """Copy the login provider's avatar onto an existing user.

    A provider that sends no picture leaves the stored avatar alone, and
    a malformed URL is logged and skipped so it never fails the login.
    Return the new URL, or None when the avatar did not change.
    """
    if not avatar_url:
        return None
    try:
        url = pydantic.HttpUrl(avatar_url)
    except pydantic.ValidationError:
        LOGGER.warning(
            'Ignoring invalid avatar URL from login provider for %s',
            _redact_email(user.email),
        )
        return None
    user.avatar_url = url
    return url


async def _login_callback(
    db: graph.Graph,
    provider: str,
    code: str,
    state: str,
    auth_settings: settings.Auth,
    valkey_client: valkey_module.Valkey | None,
) -> fastapi.responses.RedirectResponse:
    """Complete a login-intent flow handled by a login-Integration's plugin.

    Every login provider is a login-capable ``Integration``; the
    authorization-code exchange is owned by the plugin's identity
    capability handler via :func:`identity_flows.complete_login_flow`.
    Persists an :class:`imbi.common.models.IdentityConnection` once the
    local user has been resolved / provisioned.
    """
    (
        profile,
        credentials,
        integration_id,
        return_to,
    ) = await identity_flows.complete_login_flow(
        db,
        code=code,
        state_token=state,
        valkey_client=valkey_client,
    )
    if not profile.email:
        raise ValueError(
            'Login provider returned no email; cannot establish a session'
        )

    user_results = await db.match(models.User, {'email': profile.email})
    existing = user_results[0] if user_results else None
    # The merge of a new user writes its avatar, so only a linked user
    # needs one in the login record.
    new_avatar: pydantic.HttpUrl | None = None

    if existing is not None:
        if not auth_settings.oauth_auto_link_by_email:
            raise ValueError(
                f'A user with email {profile.email} already exists. '
                'OAuth auto-link by email is disabled.'
            )
        if not profile.email_verified:
            raise ValueError(
                'Refusing to auto-link login to existing '
                f'user {profile.email}: provider did not assert '
                'email_verified=true.'
            )
        user = existing
        new_avatar = _refresh_avatar(user, profile.avatar_url)
        LOGGER.info(
            'Linked login provider %s to existing user %s',
            provider,
            user.email,
        )
    else:
        if not auth_settings.oauth_auto_create_users:
            raise ValueError('User auto-creation disabled')
        user = models.User(
            email=profile.email,
            display_name=profile.name or profile.email,
            password_hash=None,
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
            avatar_url=(
                pydantic.HttpUrl(profile.avatar_url)
                if profile.avatar_url
                else None
            ),
        )
        await db.merge(user, ['email'])
        LOGGER.info(
            'Created new user %s via login provider %s',
            user.email,
            provider,
        )

    if user.is_service_account:
        raise ValueError('Service accounts cannot use login providers')

    # Persist the IdentityConnection now that we have a user_id.
    await identity_repository.upsert_connection(
        db,
        integration_id,
        user.id,
        profile,
        credentials,
    )

    at, rt, meta = await tokens.issue_token_pair(
        db,
        principal_type='user',
        principal_id=user.email,
        auth_settings=auth_settings,
    )
    await _record_login(db, user, meta['issued_at'], new_avatar)

    # Access token via the URL fragment; refresh token via an HttpOnly
    # cookie (C2) so it is never exposed in the fragment.
    target = return_to or '/dashboard'
    redirect_url = (
        f'{target}#'
        f'access_token={at}&'
        f'token_type=bearer&'
        f'expires_in='
        f'{auth_settings.access_token_expire_seconds}'
    )
    redirect = fastapi.responses.RedirectResponse(url=redirect_url)
    _set_refresh_cookie(redirect, rt)
    _set_access_cookie(redirect, at)
    return redirect
