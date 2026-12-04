"""The model calls of the assistant and the Slack bot (ADR 0018, #1046).

``POST /ai/v1/messages`` is the Anthropic Messages API, for the
``imbi-assistant`` and ``imbi-slackbot`` service accounts only (404 for
all other callers). A service sets the base URL of its Anthropic SDK
client to ``<imbi-api>/ai`` and sends its service account API key as
the bearer token. imbi-api finds the model and the credential, and
sends the request to the provider. So the credential of a provider
(a stored key, a workload identity token) never leaves imbi-api.
``POST /ai/v1/decide`` does the same for a TypeSafe decision model
(:func:`decide`).

Each request has these headers:

- ``X-Imbi-User``: the email of the user of the call.
- ``X-Imbi-Org``: the slug of the organization of the call. The user
  must be a member. For the Slack bot, the organization must have a
  Slack workspace (#1027).
- ``X-Imbi-AI-Model`` (optional): the id of the AIModel node of the
  call.

The model is, in this order:

1. The AIModel ``X-Imbi-AI-Model``, in the organization of the call.
2. The catalog model with the vendor id in ``model`` of the body (a
   conversation from before #1063).
3. The environment level, when no catalog model has that vendor id: the
   ``model`` of the body must be the configured model of the service
   (``IMBI_ASSISTANT_MODEL``, ``IMBI_SLACKBOT_MODEL``, which imbi-api
   reads too), else ``403``. It is called with the provider
   ``IMBI_AI_PROVIDER_<SERVICE>`` when it is set, else with the
   ``ANTHROPIC_API_KEY`` of imbi-api.

A catalog model gets each check of the resolver on each request
(enabled, provider, teams, spend cap, ``anthropic`` driver). The
``model`` of the body is replaced with the vendor id of the catalog
model. The response of the provider is returned with no change: a
stream (``stream: true``) as server-sent events, else JSON. An error
of the provider keeps its status and body. Each call is a row of
``ai_runtime.ai_model_calls`` with its usage and cost, so the spend cap
counts it.
"""

import asyncio
import collections.abc
import contextlib
import decimal
import json
import logging
import typing

import fastapi
import httpx
import pydantic
from fastapi import responses

from imbi.api import model_calls, secret_broker, settings
from imbi.api.auth import permissions
from imbi.api.endpoints import ai_providers
from imbi.api.llm import generate as model_generate
from imbi.common import graph, lifespan, models
from imbi.common.auth import encryption
from imbi.common.auth import permissions as common_permissions
from imbi.common.llm import drivers, prices, proxy, spend, tokens, typesafe
from imbi.common.llm import resolve as llm_resolve
from imbi.common.plugins.identity import IdentityError
from imbi.common.prompts import resolve as prompt_resolve

LOGGER = logging.getLogger(__name__)

ai_proxy_router = fastapi.APIRouter(prefix='/ai', tags=['AI Models'])

#: The services that call models through imbi-api. Each is
#: installation-wide, not an account of one organization.
SERVICES = frozenset(
    {
        common_permissions.ASSISTANT_ACCOUNT,
        common_permissions.SLACKBOT_ACCOUNT,
    }
)

USER_HEADER = proxy.USER_HEADER
ORG_HEADER = proxy.ORG_HEADER
MODEL_HEADER = proxy.MODEL_HEADER

#: The request headers that go to the provider. No other header does:
#: the credential is always the one of imbi-api.
_SENT_HEADERS = ('anthropic-version', 'anthropic-beta')
#: The response headers that go back to the service.
_RETURNED_HEADERS = ('request-id', 'retry-after', 'x-should-retry')
_VERSION = '2023-06-01'

#: A stream can run for minutes; the SDK default is 10 minutes.
TIMEOUT = httpx.Timeout(600.0, connect=10.0)

_CALLER_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
      -[:MEMBER_OF]->(o:Organization {{slug: {org}}})
RETURN o.id AS id, o.slack_team_id IS NOT NULL AS slack, u.is_admin AS admin
"""


@contextlib.asynccontextmanager
async def vendor_client_lifespan() -> collections.abc.AsyncGenerator[
    httpx.AsyncClient
]:
    """One client for the vendor hosts (``api.anthropic.com``), so that
    calls reuse connections. A custom base URL gets a pinned client for
    each call (:func:`drivers.http_client`)."""
    async with drivers.http_client(url=None, timeout=TIMEOUT) as client:
        yield client


async def _inject_vendor_client(
    context: lifespan.InjectLifespan,
) -> httpx.AsyncClient:
    return context.get_state(vendor_client_lifespan)


VendorClient = typing.Annotated[
    httpx.AsyncClient, fastapi.Depends(_inject_vendor_client)
]


class _Unauthorized(Exception):
    """The provider refused a workload identity token (``401``)."""


def _error(status: int, message: str) -> responses.JSONResponse:
    """An error in the shape of the Anthropic API, which the SDK reads."""
    return responses.JSONResponse(
        {'type': 'error', 'error': {'type': 'api_error', 'message': message}},
        status_code=status,
    )


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _cost(
    model: models.AIModel | None, usage: dict[str, typing.Any]
) -> decimal.Decimal | None:
    """The USD cost of the Anthropic ``usage``; ``None`` when unknown."""
    tokens_in = _count(usage.get('input_tokens'))
    tokens_out = _count(usage.get('output_tokens'))
    if model is None or tokens_in is None or tokens_out is None:
        return None
    creation: object = usage.get('cache_creation')
    if not isinstance(creation, dict):
        creation = {}
    return spend.usage_cost(
        {
            'tokens_in': tokens_in,
            'tokens_out': tokens_out,
            'cache_read_tokens': _count(usage.get('cache_read_input_tokens')),
            'cache_write_tokens': _count(
                usage.get('cache_creation_input_tokens')
            ),
            'cache_write_1h_tokens': _count(
                typing.cast('dict[str, object]', creation).get(
                    'ephemeral_1h_input_tokens'
                )
            ),
        },
        {field: getattr(model, field) for field in prices.FIELDS},
    )


async def _caller(
    db: graph.Graph, auth: permissions.AuthContext, user: str, org: str
) -> tuple[str, bool]:
    """The organization id of the call and the admin flag of the user.

    Raises:
        403: The user is not a member of ``org``, or for the Slack bot,
            ``org`` has no Slack workspace.

    """
    records = await db.execute(
        _CALLER_QUERY, {'email': user, 'org': org}, ['id', 'slack', 'admin']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'{user!r} is not a member of the organization {org!r}',
        )
    record = records[0]
    slack = graph.parse_agtype(record['slack']) is True
    service = typing.cast('models.ServiceAccount', auth.service_account)
    if service.slug == common_permissions.SLACKBOT_ACCOUNT and not slack:
        # The Slack bot works in the organization of its Slack workspace
        # only, as its user tokens do (#1027).
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'The organization {org!r} has no Slack workspace',
        )
    return (
        str(graph.parse_agtype(record['id'])),
        graph.parse_agtype(record['admin']) is True,
    )


async def _catalog_model(
    db: graph.Graph,
    org_id: str,
    user: str,
    admin: bool,
    ai_model_id: str | None,
    model_id: str | None,
) -> models.AIModel | None:
    """The catalog model of the call; ``None`` for the environment
    level (no ``ai_model_id``, and no catalog model has ``model_id``).

    Raises:
        403: The model is restricted to teams without the user.
        422: The model cannot be used.

    """
    if ai_model_id is None and model_id is None:
        return None
    try:
        resolved = await llm_resolve.resolve_model(
            db,
            [org_id],
            ai_model_id=ai_model_id,
            model_id=None if ai_model_id else model_id,
            email=user,
            admin=admin,
            drivers=(drivers.ANTHROPIC,),
        )
    except llm_resolve.ModelUnusable as e:
        if ai_model_id is None and e.reason == 'not_found':
            return None
        raise llm_resolve.http_error(e) from e
    return resolved.model


async def _send(
    client: httpx.AsyncClient,
    secrets: secret_broker.store.SecretStore,
    provider: models.AIProvider | None,
    env_key: str | None,
    request: httpx.Request,
) -> httpx.Response:
    """Send ``request`` with the credential of ``provider`` (else with
    ``env_key``) and return the open response.

    Raises:
        _Unauthorized: A new workload identity token also got a ``401``.
        IdentityError: No workload identity token could be minted.
        fastapi.HTTPException: 422, no credential.

    """

    async def send(credential: model_generate.Credential) -> httpx.Response:
        outgoing = client.build_request(
            'POST',
            request.url,
            content=request.content,
            headers=request.headers,
        )
        if credential.bearer:
            tokens.sign(outgoing, credential.key)
        elif credential.key:
            outgoing.headers['x-api-key'] = credential.key
        else:
            raise fastapi.HTTPException(
                status_code=422,
                detail='provider_credentials_unavailable: the AI provider '
                'has no credential',
            )
        response = await client.send(outgoing, stream=True)
        if credential.bearer and response.status_code == 401:
            await response.aclose()
            raise _Unauthorized
        return response

    if provider is None:
        return await send(model_generate.Credential(key=env_key or ''))
    return await model_generate.with_credentials(
        secrets, provider, send, lambda exc: isinstance(exc, _Unauthorized)
    )


async def _target(
    db: graph.Graph,
    service: str,
    model: models.AIModel | None,
    payload: dict[str, typing.Any],
) -> tuple[models.AIProvider | None, str | None]:
    """The provider of the call, else the environment key. Sets the
    vendor id of a catalog ``model`` in ``payload``.

    Raises:
        403: No catalog model, and the model is not the configured model
            of the service (``model_not_allowed``).
        422: There is no credential for the environment level.

    """
    if model is not None:
        payload['model'] = model.model_id
        return model.provider, None
    configured = settings.get_ai_providers()
    if payload.get('model') != configured.model_for_service(service):
        # The environment level is for the configured model of the
        # service only, as the assistant does (ADR 0018).
        raise prompt_resolve.ModelNotAllowed(
            f'The model {payload.get("model")!r} is not in the catalog'
        )
    if ref := configured.for_service(service):
        return await ai_providers.fetch_service_provider(db, ref), None
    key = settings.get_anthropic_settings().api_key
    if key is None or not key.get_secret_value():
        raise fastapi.HTTPException(
            status_code=422,
            detail='provider_credentials_unavailable: no AI provider and '
            'no ANTHROPIC_API_KEY for the environment model',
        )
    return None, key.get_secret_value()


def _failure(exc: Exception) -> responses.JSONResponse | None:
    """The response for a call that did not get a response from the
    provider; ``None`` for an error that is raised again."""
    match exc:
        case _Unauthorized():
            return _error(401, 'The AI provider refused its token')
        case IdentityError():
            return _error(
                503 if exc.retryable else 502,
                f'No workload identity token: {exc.reason}',
            )
        case drivers.UnsafeEndpoint():
            return _error(422, f'Refused the AI provider address: {exc}')
        case httpx.HTTPError():
            LOGGER.warning('The AI provider call failed: %r', exc)
            return _error(502, 'The AI provider cannot be reached')
        case _:
            return None


def _call_row(
    org_id: str,
    user: str,
    service: str,
    model: models.AIModel | None,
    model_id: str,
) -> dict[str, typing.Any]:
    """The ``ai_runtime.ai_model_calls`` row of a call."""
    return {
        'organization_id': org_id,
        'principal': user,
        'origin': service,
        'run_id': None,
        'node_id': None,
        'attempt': None,
        'idempotency_key': None,
        'prompt_ref': '',
        'prompt_version': None,
        'content_sha256': '',
        'model': model.slug if model else model_id,
        'model_id': model_id,
        'ai_model_id': model.id if model else None,
        'driver': drivers.ANTHROPIC,
        # The service stores the conversation; it is not copied here.
        'system': '',
        'messages': [],
        'output_schema': None,
    }


def _service_call(
    auth: permissions.AuthContext, user: str | None, org: str | None
) -> tuple[models.ServiceAccount, str, str]:
    """The service account, user, and organization of a call.

    Raises:
        403: The service account has no ``ai_provider:token``.
        404: The caller is not the assistant or the Slack bot.
        422: No user or organization.

    """
    service = auth.service_account
    if service is None or service.slug not in SERVICES:
        raise fastapi.HTTPException(status_code=404, detail='Not Found')
    if 'ai_provider:token' not in auth.permissions:
        raise fastapi.HTTPException(status_code=403, detail='Forbidden')
    if not user or not org:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'{USER_HEADER} and {ORG_HEADER} are required',
        )
    return service, user, org


class DecideRequest(pydantic.BaseModel):
    """A TypeSafe decision request. ``model`` is the slug or id of a
    decision model of the catalog of the organization."""

    model: str = pydantic.Field(min_length=1)
    state: typing.Any
    questions: dict[str, typing.Any] = pydantic.Field(min_length=1)


@ai_proxy_router.post('/v1/decide', include_in_schema=False)
async def decide(
    data: DecideRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    user: typing.Annotated[
        str | None, fastapi.Header(alias=USER_HEADER)
    ] = None,
    org: typing.Annotated[str | None, fastapi.Header(alias=ORG_HEADER)] = None,
) -> typesafe.DecisionResult:
    """Ask a TypeSafe decision model of the catalog, for a service with
    no provider credential. The headers are those of
    ``/v1/messages``. The cost counts against the spend cap of the
    model.

    Raises:
        403: The user is not in the organization, or the model is
            restricted to teams without the user.
        404: The caller is not the assistant or the Slack bot.
        422: No user or organization, the model cannot be used, is not
            a decision model, or its provider has no credential.
        502: The decision call failed.

    """
    _, user, org = _service_call(auth, user, org)
    org_id, admin = await _caller(db, auth, user, org)
    try:
        resolved = await llm_resolve.resolve_model(
            db,
            [org_id],
            model=data.model,
            email=user,
            admin=admin,
            drivers=('typesafe',),
        )
    except llm_resolve.ModelUnusable as e:
        raise llm_resolve.http_error(e) from e
    model = resolved.model
    if model is None or model.model_type != 'decision':
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'AI model {data.model!r} is not a decision model',
        )
    provider = model.provider
    api_key = encryption.decrypt_config_value(provider.credentials_encrypted)
    if not api_key:
        raise fastapi.HTTPException(
            status_code=422,
            detail='provider_credentials_unavailable: the AI provider '
            'has no credential',
        )
    try:
        result = await typesafe.decide(
            api_key,
            drivers.resolve_base_url(provider.driver, provider.base_url) or '',
            model.model_id,
            data.state,
            data.questions,
        )
    except typesafe.DecisionError as e:
        raise fastapi.HTTPException(status_code=502, detail=str(e)) from e
    await spend.record_decision(db, org_id, model, result['usage'])
    return result


@ai_proxy_router.post('/v1/messages', include_in_schema=False)
async def create_message(
    request: fastapi.Request,
    db: graph.Pool,
    secrets: secret_broker.Store,
    calls: model_calls.Store,
    vendor_client: VendorClient,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
    user: typing.Annotated[
        str | None, fastapi.Header(alias=USER_HEADER)
    ] = None,
    org: typing.Annotated[str | None, fastapi.Header(alias=ORG_HEADER)] = None,
    ai_model_id: typing.Annotated[
        str | None, fastapi.Header(alias=MODEL_HEADER)
    ] = None,
) -> fastapi.Response:
    """Send an Anthropic Messages API request to the provider of the
    model of the call. See the module documentation.

    Raises:
        403: The user is not in the organization, the model is
            restricted to teams without the user, or the Slack bot calls
            for an organization without a Slack workspace.
        404: The caller is not the assistant or the Slack bot.
        422: No user or organization, the model cannot be used (such as
            ``spend_cap``), or there is no credential.

    """
    service, user, org = _service_call(auth, user, org)
    try:
        body: object = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise fastapi.HTTPException(
            status_code=422, detail='The body must be a JSON object'
        )
    payload = typing.cast('dict[str, typing.Any]', body)
    requested = payload.get('model')
    org_id, admin = await _caller(db, auth, user, org)
    model = await _catalog_model(
        db,
        org_id,
        user,
        admin,
        ai_model_id,
        requested if isinstance(requested, str) else None,
    )
    provider, env_key = await _target(db, service.slug, model, payload)
    base_url = typing.cast(
        'str',
        drivers.resolve_base_url(
            drivers.ANTHROPIC, provider.base_url if provider else None
        ),
    )
    headers = {
        name: value
        for name in _SENT_HEADERS
        if (value := request.headers.get(name))
    }
    headers.setdefault('anthropic-version', _VERSION)
    headers['content-type'] = 'application/json'
    outgoing = httpx.Request(
        'POST',
        f'{base_url}/v1/messages',
        content=json.dumps(payload).encode(),
        headers=headers,
    )
    row, _new = await calls.start(
        _call_row(org_id, user, service.slug, model, payload['model']),
        TIMEOUT.read or 600.0,
    )

    # A pinned client of this call, closed with it; else the shared one.
    owned = (
        None
        if drivers.is_vendor_url(base_url)
        else drivers.http_client(url=base_url, timeout=TIMEOUT)
    )
    client = owned or vendor_client
    try:
        response = await _send(client, secrets, provider, env_key, outgoing)
    except Exception as exc:
        if owned is not None:
            await owned.aclose()
        await calls.finish(row['id'], 'failed', error=type(exc).__name__)
        failure = _failure(exc)
        if failure is None:
            raise
        return failure

    async def finish(usage: dict[str, typing.Any], status: str) -> None:
        await calls.finish(
            row['id'],
            status,
            error=str(response.status_code) if status == 'failed' else None,
            usage=usage,
            cost_usd=_cost(model, usage),
            provider_request_id=response.headers.get('request-id'),
        )

    returned = {
        name: value
        for name in _RETURNED_HEADERS
        if (value := response.headers.get(name))
    }
    if response.status_code < 400 and payload.get('stream'):
        return responses.StreamingResponse(
            _relay(response, owned, finish),
            status_code=response.status_code,
            headers=returned,
            media_type='text/event-stream',
        )
    try:
        content = await response.aread()
    except Exception as exc:
        # The provider got the request; it can have used the tokens.
        await calls.finish(
            row['id'], 'outcome_unknown', error=type(exc).__name__
        )
        failure = _failure(exc)
        if failure is None:
            raise
        return failure
    finally:
        await response.aclose()
        if owned is not None:
            await owned.aclose()
    await _finish_json(finish, response.status_code, content)
    return fastapi.Response(
        content,
        status_code=response.status_code,
        headers=returned,
        media_type=response.headers.get('content-type'),
    )


async def _finish_json(
    finish: collections.abc.Callable[
        [dict[str, typing.Any], str], collections.abc.Awaitable[None]
    ],
    status_code: int,
    content: bytes,
) -> None:
    """Record a JSON answer. A failed write is logged only: the provider
    completed the call, and an error makes the SDK send it again, with
    one more provider call for each retry."""
    try:
        if status_code >= 400:
            await finish({}, 'failed')
        else:
            await finish(_json_usage(content), 'succeeded')
    except Exception:
        LOGGER.exception('Cannot record the AI model call')


def _json_usage(content: bytes) -> dict[str, typing.Any]:
    """The ``usage`` of a JSON answer; ``{}`` when it has none."""
    try:
        data: object = json.loads(content)
    except ValueError:
        return {}
    usage = (
        typing.cast('dict[str, object]', data).get('usage')
        if isinstance(data, dict)
        else None
    )
    return (
        typing.cast('dict[str, typing.Any]', usage)
        if isinstance(usage, dict)
        else {}
    )


async def _relay(
    response: httpx.Response,
    owned: httpx.AsyncClient | None,
    finish: collections.abc.Callable[
        [dict[str, typing.Any], str], collections.abc.Awaitable[None]
    ],
) -> collections.abc.AsyncIterator[bytes]:
    """Yield the events of the provider unchanged, and read the usage
    from ``message_start`` and ``message_delta`` on the way."""
    usage: dict[str, typing.Any] = {}
    complete = False
    pending = b''
    try:
        async for chunk in response.aiter_bytes():
            pending += chunk
            *lines, pending = pending.split(b'\n')
            for line in lines:
                if not line.startswith(b'data:'):
                    continue
                try:
                    event = json.loads(line[5:])
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                data = typing.cast('dict[str, typing.Any]', event)
                found: object = None
                if data.get('type') == 'message_start':
                    message = data.get('message')
                    if isinstance(message, dict):
                        found = typing.cast('dict[str, object]', message).get(
                            'usage'
                        )
                elif data.get('type') == 'message_delta':
                    found = data.get('usage')
                elif data.get('type') == 'message_stop':
                    complete = True
                if isinstance(found, dict):
                    usage.update(
                        (k, v)
                        for k, v in typing.cast(
                            'dict[str, object]', found
                        ).items()
                        if v is not None
                    )
            # Parse first: a disconnect at the yield keeps this usage.
            yield chunk
    finally:
        await response.aclose()
        if owned is not None:
            await owned.aclose()
        # A disconnect can cancel the relay; the spend still counts.
        # A failed write is logged only: the client has the stream.
        try:
            await asyncio.shield(
                finish(usage, 'succeeded' if complete else 'outcome_unknown')
            )
        except Exception:
            LOGGER.exception('Cannot record the AI model call')


__all__ = ['ai_proxy_router']
