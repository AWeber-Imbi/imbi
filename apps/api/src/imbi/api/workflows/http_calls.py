"""Send the request of a workflow HTTP request step.

imbi-api sends the request, so the engine never sees the secret of the
step. The rules of every request:

- No redirect is followed: a ``3xx`` is the response.
- The host must resolve to public addresses only (SSRF), unless
  ``IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES`` is on. The connection
  goes to an address from that one lookup.
- The response body is at most :data:`http.MAX_RESPONSE_BYTES`.
- Each exact occurrence of the secret in the response headers and body
  is replaced with :data:`REDACTED`.

A request with a secret also needs ``https``; the broker checks that
the binding lists the host.
"""

import asyncio
import dataclasses
import typing

import httpx
import orjson
import pydantic

from imbi.common.llm import drivers
from imbi.common.workflows.registry import http

REDACTED = '[redacted]'


class CallError(Exception):
    """The request failed before a response. ``code`` is the step's
    error code; ``retry`` says whether another attempt can pass."""

    def __init__(self, code: str, *, retry: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retry = retry


@dataclasses.dataclass(frozen=True)
class Request:
    """A rendered request, without its secret."""

    method: http.Method
    url: str
    headers: dict[str, str]
    query: dict[str, str]
    body: pydantic.JsonValue = None


def target(url: str, *, secret: bool) -> httpx.URL:
    """Return the URL to send to, with a lower case host.

    Raises:
        CallError: ``invalid_url``: not an http or https URL with a
            host. ``https_required``: a request with a secret over
            http.

    """
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        raise CallError('invalid_url', retry=False) from None
    if parsed.scheme not in ('http', 'https') or not parsed.host:
        raise CallError('invalid_url', retry=False)
    if secret and parsed.scheme != 'https':
        raise CallError('https_required', retry=False)
    return parsed


def _redact(value: bytes, secret: bytes | None) -> bytes:
    return value.replace(secret, REDACTED.encode()) if secret else value


def _is_json(content_type: str) -> bool:
    media = content_type.partition(';')[0].strip().lower()
    return media == 'application/json' or media.endswith('+json')


def _output(
    response: httpx.Response, content: bytes, secret: bytes | None
) -> dict[str, typing.Any]:
    """Return the step output of a response, with the secret redacted.

    A body that is not JSON, or that holds a NUL character (Postgres
    does not store one), is text.
    """
    headers: dict[str, str] = {}
    for name, value in response.headers.multi_items():
        clean = _redact(value.encode(), secret).decode(errors='replace')
        key = name.lower()
        headers[key] = f'{headers[key]}, {clean}' if key in headers else clean
    body = _redact(content, secret)
    output: dict[str, typing.Any] = {
        'status': response.status_code,
        'headers': headers,
        'json': None,
        'text': None,
    }
    if _is_json(headers.get('content-type', '')) and b'\\u0000' not in body:
        try:
            output['json'] = orjson.loads(body)
        except orjson.JSONDecodeError:
            pass
        else:
            return output
    if body:
        output['text'] = body.decode(errors='replace').replace(
            '\x00', '\ufffd'
        )
    return output


async def send(
    request: Request,
    url: httpx.URL,
    *,
    timeout: float,  # noqa: ASYNC109 - the limit of the whole request
    allow_private: bool,
    secret: tuple[str, str, bytes] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, typing.Any]:
    """Send ``request`` to ``url`` (:func:`target`) and return the step
    output of the response.

    ``secret`` is ``(header, prefix, value)``: the header is set to the
    prefix and the value. ``transport`` replaces the pinned transport
    (a test seam).

    Raises:
        CallError: The request did not get a whole response.

    """
    headers = dict(request.headers)
    if secret is not None:
        header, prefix, value = secret
        headers[header] = prefix + value.decode()
    body: dict[str, typing.Any] = {}
    if isinstance(request.body, str):
        body['content'] = request.body.encode()
    elif request.body is not None:
        body['json'] = request.body
    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        transport=transport
        or drivers.pinned_transport(allow_private=allow_private),
    ) as client:
        try:
            async with asyncio.timeout(timeout):
                return await _exchange(
                    client,
                    client.build_request(
                        request.method,
                        url.copy_merge_params(request.query),
                        headers=headers,
                        **body,
                    ),
                    None if secret is None else secret[2],
                )
        except drivers.UnsafeEndpoint:
            raise CallError('address_not_allowed', retry=False) from None
        except (TimeoutError, httpx.TimeoutException):
            raise CallError('http_timeout', retry=True) from None
        except httpx.LocalProtocolError:
            raise CallError('invalid_request', retry=False) from None
        except httpx.TransportError:
            raise CallError('http_transport_error', retry=True) from None


async def _exchange(
    client: httpx.AsyncClient, request: httpx.Request, secret: bytes | None
) -> dict[str, typing.Any]:
    response = await client.send(request, stream=True)
    try:
        content = b''
        async for chunk in response.aiter_bytes():
            content += chunk
            if len(content) > http.MAX_RESPONSE_BYTES:
                raise CallError('response_too_large', retry=False)
    finally:
        await response.aclose()
    return _output(response, content, secret)
