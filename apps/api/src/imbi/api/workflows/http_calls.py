"""Send the request of a workflow HTTP request step.

imbi-api sends the request, so the engine never sees the secret of the
step. The rules of every request:

- No redirect is followed: a ``3xx`` is the response.
- The host must resolve to public addresses only (SSRF), unless
  ``IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES`` is on. The connection
  goes to an address from that one lookup.
- The response body is at most :data:`http.MAX_RESPONSE_BYTES` as
  sent; a compressed body is refused.
- The secret is replaced with :data:`REDACTED` in the response headers
  and body: as sent, JSON escaped, and percent-encoded, and in each
  string of a parsed JSON body.
- A step cannot set a header of :data:`http.RESERVED_HEADERS`, or the
  header of its secret.

A request with a secret also needs ``https`` on port 443; the broker
checks that the binding lists the host in ``allowed_hosts``.
"""

import asyncio
import dataclasses
import json
import typing
import urllib.parse
from collections import abc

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
            host, or a URL with a user name or password.
            ``https_required``: a request with a secret over http, or
            to a port other than 443.

    """
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        raise CallError('invalid_url', retry=False) from None
    if (
        parsed.scheme not in ('http', 'https')
        or not parsed.host
        or parsed.userinfo
    ):
        raise CallError('invalid_url', retry=False)
    if secret and (parsed.scheme != 'https' or parsed.port not in (None, 443)):
        raise CallError('https_required', retry=False)
    return parsed


def check_headers(
    rendered: abc.Iterable[str], secret_header: str | None
) -> None:
    """Refuse the rendered header names of a step.

    Raises:
        CallError: ``header_not_allowed``: a header that imbi-api sets
            (:data:`http.RESERVED_HEADERS`), or the secret's header, in
            any case.

    """
    names = {name.lower() for name in rendered}
    if names & http.RESERVED_HEADERS or (
        secret_header is not None and secret_header.lower() in names
    ):
        raise CallError('header_not_allowed', retry=False)


def request_headers(
    rendered: dict[str, str], secret: tuple[str, str, bytes] | None
) -> dict[str, str]:
    """Return the headers to send: ``rendered`` (:func:`check_headers`),
    and the secret's header set to its prefix and value."""
    check_headers(rendered, None if secret is None else secret[0])
    found = dict(rendered) | {'Accept-Encoding': 'identity'}
    if secret is not None:
        header, prefix, value = secret
        found[header] = prefix + value.decode()
    return found


def _forms(secret: bytes) -> list[bytes]:
    """The forms of ``secret`` to redact in raw text: as sent, JSON
    escaped, and percent-encoded."""
    text = secret.decode(errors='replace')
    escaped = json.dumps(text)[1:-1]
    return sorted(
        {
            secret,
            orjson.dumps(text)[1:-1],
            escaped.encode(),
            escaped.replace('/', '\\/').encode(),
            urllib.parse.quote(text, safe='').encode(),
            urllib.parse.quote_plus(text, safe='').encode(),
        },
        key=len,
        reverse=True,
    )


def _redact(value: bytes, secret: bytes | None) -> bytes:
    if not secret:
        return value
    for form in _forms(secret):
        value = value.replace(form, REDACTED.encode())
    return value


def _holds_secret(name: str, secret: bytes | None) -> bool:
    """Whether header ``name`` holds a form of ``secret`` in any letter
    case: httpx gives names in lower case."""
    if not secret:
        return False
    lowered = name.encode().lower()
    return any(form.lower() in lowered for form in _forms(secret))


def _redact_json(value: typing.Any, secret: str) -> typing.Any:
    """Redact ``secret`` in every string key and value of a parsed JSON
    document, so an escape that the byte pass missed cannot reveal
    it."""
    if isinstance(value, str):
        return value.replace(secret, REDACTED)
    if isinstance(value, list):
        return [
            _redact_json(each, secret)
            for each in typing.cast(list[object], value)
        ]
    if isinstance(value, dict):
        return {
            _redact_json(k, secret): _redact_json(v, secret)
            for k, v in typing.cast(dict[str, typing.Any], value).items()
        }
    return value


def _is_json(content_type: str) -> bool:
    media = content_type.partition(';')[0].strip().lower()
    return media == 'application/json' or media.endswith('+json')


def _output(
    response: httpx.Response, content: bytes, secret: bytes | None
) -> dict[str, typing.Any]:
    """Return the step output of a response, with the secret redacted.

    A header whose name holds the secret is left out. A body that is
    not JSON, or that holds a NUL character (Postgres does not store
    one), is text.
    """
    headers: dict[str, str] = {}
    for name, value in response.headers.multi_items():
        if _holds_secret(name, secret):
            continue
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
            document = orjson.loads(body)
        except orjson.JSONDecodeError:
            pass
        else:
            output['json'] = (
                _redact_json(document, secret.decode(errors='replace'))
                if secret
                else document
            )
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
    prefix and the value (:func:`request_headers`). ``transport`` replaces the
    pinned transport (a test seam).

    Raises:
        CallError: The request is not valid, or did not get a whole
            response.

    """
    sent = request_headers(request.headers, secret)
    body: dict[str, typing.Any] = {}
    if isinstance(request.body, str):
        body['content'] = request.body.encode()
    elif request.body is not None:
        body['json'] = request.body
    transport = transport or drivers.pinned_transport(
        allow_private=allow_private
    )
    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        transport=transport,
    ) as client:
        try:
            async with asyncio.timeout(timeout):
                return await _exchange(
                    transport,
                    client.build_request(
                        request.method,
                        url.copy_merge_params(request.query)
                        if request.query
                        else url,
                        headers=sent,
                        **body,
                    ),
                    None if secret is None else secret[2],
                )
        except drivers.UnsafeEndpoint:
            raise CallError('address_not_allowed', retry=False) from None
        except (TimeoutError, httpx.TimeoutException):
            raise CallError('http_timeout', retry=True) from None
        except (httpx.LocalProtocolError, UnicodeEncodeError):
            raise CallError('invalid_request', retry=False) from None
        except httpx.TransportError:
            raise CallError('http_transport_error', retry=True) from None


async def _exchange(
    transport: httpx.AsyncBaseTransport,
    request: httpx.Request,
    secret: bytes | None,
) -> dict[str, typing.Any]:
    """Send one request on ``transport`` and read the response as sent.

    The client is not used to send, because it parses the ``Location``
    of a ``3xx`` even when it does not follow it, and an invalid one
    would lose the response. The body is not decoded: a compressed
    body could grow past the cap, so one is refused.
    """
    response = await transport.handle_async_request(request)
    try:
        encoding = response.headers.get('content-encoding', 'identity')
        if encoding.strip().lower() != 'identity':
            raise CallError('response_encoded', retry=False)
        content = bytearray()
        async for chunk in response.aiter_raw():
            content += chunk
            if len(content) > http.MAX_RESPONSE_BYTES:
                raise CallError('response_too_large', retry=False)
    finally:
        await response.aclose()
    return _output(response, bytes(content), secret)
