"""Runner, executor, and agent credentials (ADR 0022).

imbi-api mints every credential of a runner:

- The **runner credential** and the **executor credential** come from
  registration. Each is a random secret with a prefix (``ihr_``,
  ``ihe_``). Imbi stores only its SHA-256 hash. It is not a JWT, so a
  route outside the harness refuses it as an invalid token.
- The **agent token** comes from a claim. It is a JWT for the service
  account of the task's agent, with the audience :data:`AUDIENCE` and
  the chain, attempt, runner, and organization of the claim. The shared
  token check (:func:`imbi.common.auth.core.verify_token`) names no
  audience, so PyJWT refuses a token that has one: every route outside
  the harness refuses an agent token.

A claim is valid only while its chain is pinned to the runner in that
attempt: :mod:`imbi.api.harness.auth` checks this on every call. So
the lease sweep makes every token of a lost runner invalid at once,
and the long :data:`AGENT_TOKEN_TTL_SECONDS` is only a ceiling.

The **proxy token** also comes from a claim (egress proxy plan 5.1).
It gives the pod of the chain the host names and the CIDRs (with their
TCP ports) of its egress grants at the egress proxy. It is signed with
its own key, not the API key, so the proxy cannot mint API tokens.
"""

import dataclasses
import datetime
import hashlib
import secrets
import time
import typing
import uuid

import fastapi
import jwt

from imbi.common.auth import core, permissions

#: The audience of an agent token.
AUDIENCE = 'imbi-harness'
#: The ``type`` claim of an agent token.
AGENT_TOKEN_TYPE = 'harness_agent'
#: The ceiling of an agent token. A task can wait days on a person.
AGENT_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60

#: The issuer and audience of a proxy token.
PROXY_ISSUER = 'imbi-api'
PROXY_AUDIENCE = 'imbi-egress-proxy'
#: The longest proxy token. The runner sends it as a Basic credential
#: (4/3 larger), and the proxy reads at most 8 KiB of request head
#: (``MAX_HEAD_BYTES`` in ``proxy/src/request.rs``).
MAX_PROXY_TOKEN_BYTES = 4096

RUNNER_PREFIX = 'ihr_'
EXECUTOR_PREFIX = 'ihe_'

_CLAIMS = (
    'sub',
    'jti',
    'type',
    'exp',
    'aud',
    'chain',
    'attempt',
    'runner',
    'org',
)


@dataclasses.dataclass(frozen=True)
class AgentGrant:
    """What an agent token allows: the tasks of one chain attempt."""

    chain_id: uuid.UUID
    attempt: int
    runner_id: uuid.UUID
    organization_id: str


def new_secret(prefix: str) -> tuple[str, str]:
    """Return a new credential with ``prefix`` and its hash."""
    token = prefix + secrets.token_urlsafe(32)
    return token, hash_secret(token)


def hash_secret(token: str) -> str:
    """Return the stored hash of a runner or executor credential."""
    return hashlib.sha256(token.encode()).hexdigest()


def mint_agent_token(
    service_account: str, grant: AgentGrant
) -> tuple[str, datetime.datetime]:
    """Return an agent token for ``service_account`` and its expiry."""
    settings = permissions.auth_settings()
    now = datetime.datetime.now(datetime.UTC)
    expires = now + datetime.timedelta(seconds=AGENT_TOKEN_TTL_SECONDS)
    token = jwt.encode(
        {
            'sub': service_account,
            'jti': secrets.token_urlsafe(16),
            'type': AGENT_TOKEN_TYPE,
            'aud': AUDIENCE,
            'iat': now,
            'exp': expires,
            'chain': str(grant.chain_id),
            'attempt': grant.attempt,
            'runner': str(grant.runner_id),
            'org': grant.organization_id,
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    return token, expires


def mint_agent_api_token(
    service_account: str,
    grant: AgentGrant,
    *,
    organization_slug: str,
    agent_id: str,
    task_id: str,
    lease_seconds: int,
    accountable: str | None = None,
) -> tuple[str, datetime.datetime]:
    """Return an agent API token and its expiry (harness plan P7).

    With ``accountable`` (the email of a person), the token has only the
    permissions that the person has too (a swarm ticket, ADR 0029).

    The runner relays the agent's Imbi tool calls with it. Its audience
    is :data:`imbi.common.auth.core.AGENT_API_AUDIENCE`, so the harness
    routes refuse it, and it works on the normal API routes with the
    service account's roles (:mod:`imbi.api.auth.agent_api` refuses
    the sensitive ones). It lives one lease: each runner heartbeat
    returns a new one.
    """
    settings = permissions.auth_settings()
    now = datetime.datetime.now(datetime.UTC)
    expires = now + datetime.timedelta(seconds=lease_seconds)
    token = jwt.encode(
        {
            'sub': service_account,
            'jti': secrets.token_urlsafe(16),
            'type': core.AGENT_API_TOKEN_TYPE,
            'aud': core.AGENT_API_AUDIENCE,
            'iat': now,
            'exp': expires,
            'org': grant.organization_id,
            'org_slug': organization_slug,
            'agent': agent_id,
            'chain': str(grant.chain_id),
            'task': task_id,
            'attempt': grant.attempt,
            'runner': str(grant.runner_id),
            **({'accountable': accountable} if accountable else {}),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    return token, expires


def mint_proxy_token(
    secret: str,
    *,
    chain_id: uuid.UUID | str,
    attempt: int,
    pod: uuid.UUID | str,
    hosts: list[str],
    cidrs: list[dict[str, typing.Any]],
    now: int | None = None,
    ttl: int = AGENT_TOKEN_TTL_SECONDS,
) -> str:
    """Return the proxy token of a claim: HS256, signed with ``secret``.

    The claims and their order are a contract with the proxy (C1, the
    fixture ``proxy/tests/contract.json``). ``hosts`` are the held host
    names (port 443). ``cidrs`` are ``{"nets", "ports"}`` entries
    (:func:`imbi.api.harness.egress.proxy_cidrs`): the proxy allows an
    internal address in one of ``nets`` on one of ``ports``. ``now`` and
    ``ttl`` let a test make the fixture token again.
    """
    iat = int(time.time()) if now is None else now
    return jwt.encode(
        {
            'iss': PROXY_ISSUER,
            'aud': PROXY_AUDIENCE,
            'iat': iat,
            'exp': iat + ttl,
            'chain': str(chain_id),
            'attempt': attempt,
            'pod': str(pod),
            'hosts': sorted(set(hosts)),
            'cidrs': cidrs,
        },
        secret,
        algorithm='HS256',
    )


def is_agent_token(token: str) -> bool:
    """Return whether ``token`` says that it is an agent token.

    The signature is not checked here; :func:`verify_agent_token` does.
    """
    try:
        claims = jwt.decode(token, options={'verify_signature': False})
    except jwt.InvalidTokenError:
        return False
    return claims.get('aud') == AUDIENCE


def _unauthorized(message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=401,
        detail={'error': 'invalid_agent_token', 'message': message},
    )


def verify_agent_token(token: str) -> tuple[str, AgentGrant]:
    """Return the service account slug and the grant of an agent token.

    Raises:
        401: ``invalid_agent_token``: the token is not a valid agent
            token.

    """
    settings = permissions.auth_settings()
    try:
        claims: dict[str, typing.Any] = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            audience=AUDIENCE,
            options={'require': list(_CLAIMS)},
        )
        if claims['type'] != AGENT_TOKEN_TYPE:
            raise _unauthorized('Not an agent token')
        return str(claims['sub']), AgentGrant(
            chain_id=uuid.UUID(str(claims['chain'])),
            attempt=int(claims['attempt']),
            runner_id=uuid.UUID(str(claims['runner'])),
            organization_id=str(claims['org']),
        )
    except (jwt.InvalidTokenError, KeyError, ValueError) as err:
        raise _unauthorized('Invalid agent token') from err
