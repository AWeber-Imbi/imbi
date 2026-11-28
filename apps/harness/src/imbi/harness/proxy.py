"""The loopback model proxy (plan section 6.4).

The CLI gets the proxy address and a placeholder key. The proxy puts
the real key on a request and forwards it, with its query, to the
upstream only for ``POST /v1/messages`` and
``POST /v1/messages/count_tokens`` with a ``Content-Length`` body. It
answers ``HEAD /api/hello`` itself. It refuses every other method,
path (no normalization: ``/v1/messages/../files`` is refused), an
absolute-form target, a fragment, a query with ``/``, ``\\``, or
``..``, and a chunked body, with no upstream call. It forwards a target
built from the checked path and query only. The
model's ``Bash`` can reach the proxy too (plan section 6.4), so the
key opens only these routes.

There is one proxy for each task. For a ``POST /v1/messages`` it reads
``usage`` from the response (the ``message_start`` and
``message_delta`` events of a stream, or the JSON body) and gives the
model, the counts, and the message id to ``meter`` before the response
ends, so the next call sees the new budget. When ``allowed`` returns
false (the budget is spent), it refuses a new call with no upstream
call. The overshoot is one model call (ADR 0020).

The credential comes from ``key`` on each call, so a refresh replaces
it and a call in progress keeps the old one. A vendor access token
(WIF plan 4.7) goes in ``Authorization: Bearer``, not in
``x-api-key``. After a ``401`` for a credential with an expiry, the
proxy calls ``refresh`` with the failed token and sends the call again
one time with the new token. The client has no response bytes yet, so
this is also safe for a stream.
"""

import datetime  # noqa: TC003 - NamedTuple reads its annotations
import http.client
import http.server
import json
import socket
import threading
import typing
import urllib.parse

from imbi.harness import addresses

#: ``meter(model, usage, message_id)``: the model id, the ``usage``
#: fields, and the message id of one call. ``usage`` is empty and
#: ``message_id`` is ``None`` when the response had none.
type Meter = typing.Callable[[str, dict[str, typing.Any], str | None], None]


class Credential(typing.NamedTuple):
    """The upstream key, its expiry, and whether it is an OAuth access
    token (``Authorization: Bearer``)."""

    value: str
    expires_at: datetime.datetime | None = None
    bearer: bool = False


#: The largest JSON response body that the proxy reads usage from.
_JSON_LIMIT = 64 * 1024 * 1024
_SPENT = json.dumps(
    {
        'type': 'error',
        'error': {
            'type': 'invalid_request_error',
            'message': 'The task budget is spent.',
        },
    }
).encode()

#: Request headers that the proxy does not forward. ``Accept-Encoding``
#: is removed so that P5 can read ``usage`` from the response.
_DROP = frozenset(
    {
        'accept-encoding',
        'authorization',
        'connection',
        'content-length',
        'host',
        'keep-alive',
        'proxy-authorization',
        'transfer-encoding',
        'x-api-key',
    }
)
_BETA = 'anthropic-beta'
#: The API beta that enables ``Authorization: Bearer`` access tokens.
_OAUTH_BETA = 'oauth-2025-04-20'
#: The largest request body. The Anthropic Messages API takes requests
#: of up to 32 MB, which images and long contexts can reach; a larger
#: body cannot succeed upstream.
MAX_BODY = 32 * 1024 * 1024
#: The only paths that go upstream, for POST.
_ROUTES = frozenset({'/v1/messages', '/v1/messages/count_tokens'})
_HOP = frozenset(
    {
        'connection',
        'content-length',
        'keep-alive',
        'transfer-encoding',
    }
)


class _Usage:
    """The model and the ``usage`` fields of one response."""

    def __init__(self, request: bytes, stream: bool) -> None:
        self.model = ''
        self.message_id: str | None = None
        self.counts: dict[str, typing.Any] = {}
        self.stream = stream
        self.buffer = b''
        try:
            body = json.loads(request)
            self.model = str(body.get('model') or '')
        except (ValueError, AttributeError):
            pass

    def feed(self, chunk: bytes) -> None:
        if len(self.buffer) + len(chunk) > _JSON_LIMIT:
            return
        self.buffer += chunk
        if self.stream:
            *lines, self.buffer = self.buffer.split(b'\n')
            for line in lines:
                if line.startswith(b'data:'):
                    self._event(line[5:])

    def finish(self) -> None:
        if not self.stream:
            self._message(self._json(self.buffer))

    @staticmethod
    def _json(raw: bytes) -> dict[str, typing.Any]:
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def _event(self, raw: bytes) -> None:
        event = self._json(raw)
        if event.get('type') == 'message_start':
            self._message(event.get('message') or {})
        elif event.get('type') == 'message_delta':
            self._add(event.get('usage'))

    def _message(self, message: dict[str, typing.Any]) -> None:
        self.model = str(message.get('model') or self.model)
        if isinstance(message_id := message.get('id'), str) and message_id:
            self.message_id = message_id
        self._add(message.get('usage'))

    def _add(self, usage: typing.Any) -> None:
        if isinstance(usage, dict):
            self.counts |= {
                key: value
                for key, value in typing.cast(
                    'dict[str, typing.Any]', usage
                ).items()
                if value is not None
            }


def _nominated(values: list[str]) -> frozenset[str]:
    """The header names that a ``Connection`` header nominates as
    hop-by-hop (RFC 9110 section 7.6.1)."""
    return frozenset(
        name.strip().lower()
        for value in values
        for name in value.split(',')
        if name.strip()
    )


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(  # noqa: PLR0913 - keyword-only inputs
        self,
        upstream: str,
        key: typing.Callable[[], Credential],
        *,
        litellm: bool,
        meter: Meter | None,
        allowed: typing.Callable[[], bool] | None,
        refresh: typing.Callable[[str], None] | None,
        allow_private: bool,
    ) -> None:
        super().__init__(('127.0.0.1', 0), _Handler)
        self.allow_private = allow_private
        self.upstream = urllib.parse.urlsplit(upstream)
        self.key = key
        self.refresh = refresh
        self.litellm = litellm
        self.meter = meter
        self.allowed = allowed
        #: One metered call at a time: the budget check, the call, and
        #: the usage report. Otherwise N calls at once all pass the
        #: check and overshoot by N calls; ADR 0020 allows one.
        # ponytail: parallel subagents wait for each other's model calls
        # (accepted in rev 1); a budget reservation would let them run.
        self.metered = threading.Lock()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self) -> None:
        self._refuse(404)

    def do_HEAD(self) -> None:
        if self.path == '/api/hello':
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self._refuse(404)

    def do_POST(self) -> None:
        # An absolute-form (http://host/...) or a //host/... target has
        # a host part.
        target = urllib.parse.urlsplit(self.path)
        if (
            '#' in self.path
            or target.scheme
            or target.netloc
            or target.path not in _ROUTES
            or any(part in target.query for part in ('/', '\\', '..'))
        ):
            self._refuse(404)
        elif 'Transfer-Encoding' in self.headers or (
            not (self.headers.get('Content-Length') or '').isdigit()
        ):
            self._refuse(411)
        elif int(self.headers['Content-Length']) > MAX_BODY:
            # No read: the connection closes with the body unread.
            self._refuse(413)
        else:
            # Only the checked parts go upstream, never the raw target.
            query = f'?{target.query}' if target.query else ''
            self._forward(target.path + query)

    def _refuse(self, status: int) -> None:
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True

    def log_message(self, format: str, *args: typing.Any) -> None:  # noqa: A002
        """Log nothing: a request line can hold a prompt fragment."""

    def _forward(self, target: str) -> None:
        server = typing.cast('_Server', self.server)
        body = self.rfile.read(int(self.headers['Content-Length']))
        if target.split('?')[0] != '/v1/messages':
            self._call(target, body, metered=False)
            return
        with server.metered:
            self._call(target, body, metered=True)

    def _call(self, target: str, body: bytes, *, metered: bool) -> None:
        server = typing.cast('_Server', self.server)
        drop = _DROP | _nominated(self.headers.get_all('Connection') or [])
        if metered and server.allowed is not None and not server.allowed():
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(_SPENT)))
            self.end_headers()
            self.wfile.write(_SPENT)
            return
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in drop
        }
        key = server.key()
        try:
            upstream, response = self._send(target, body, headers, key)
        except addresses.UnsafeEndpoint:
            # No connection was made, so the key went nowhere.
            self._refuse(502)
            return
        try:
            if (
                response.status == http.client.UNAUTHORIZED
                and key.expires_at is not None
                and server.refresh is not None
            ):
                server.refresh(key.value)
                if (new := server.key()).value != key.value:
                    upstream.close()
                    try:
                        upstream, response = self._send(
                            target, body, headers, new
                        )
                    except addresses.UnsafeEndpoint:
                        # The retry resolves again; the same rule applies.
                        self._refuse(502)
                        return
            self.send_response(response.status)
            hop = _HOP | _nominated(
                response.headers.get_all('Connection') or []
            )
            for name, value in response.getheaders():
                if name.lower() not in hop:
                    self.send_header(name, value)
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            usage = _Usage(
                body,
                'text/event-stream'
                in (response.getheader('Content-Type') or ''),
            )
            while chunk := response.read1(65536):
                usage.feed(chunk)
                self.wfile.write(b'%x\r\n%s\r\n' % (len(chunk), chunk))
                self.wfile.flush()
            if metered and response.status == http.client.OK and server.meter:
                usage.finish()
                server.meter(usage.model, usage.counts, usage.message_id)
            self.wfile.write(b'0\r\n\r\n')
        finally:
            upstream.close()

    def _send(
        self,
        target: str,
        body: bytes,
        headers: dict[str, str],
        key: Credential,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        server = typing.cast('_Server', self.server)
        headers = dict(headers)
        if not key.bearer:
            headers['x-api-key'] = key.value
        if key.bearer or server.litellm:
            headers['Authorization'] = f'Bearer {key.value}'
        if key.bearer:
            # The API accepts a bearer access token only with this beta.
            flags = [
                flag.strip()
                for name in [n for n in headers if n.lower() == _BETA]
                for flag in headers.pop(name).split(',')
                if flag.strip()
            ]
            if _OAUTH_BETA not in flags:
                flags.append(_OAUTH_BETA)
            headers[_BETA] = ','.join(flags)
        connection_class = (
            http.client.HTTPSConnection
            if server.upstream.scheme == 'https'
            else http.client.HTTPConnection
        )
        upstream = connection_class(server.upstream.netloc, timeout=600)
        if not server.allow_private:
            _pin(upstream, server.upstream.hostname or '')
        try:
            upstream.request(
                self.command,
                server.upstream.path.rstrip('/') + target,
                body=body,
                headers=headers,
            )
            return upstream, upstream.getresponse()
        except BaseException:
            upstream.close()
            raise


def _pin(connection: http.client.HTTPConnection, host: str) -> None:
    """Make ``connection`` connect only to a checked address of ``host``
    (:func:`imbi.harness.addresses.resolve`), from one lookup, so that
    a DNS answer that changes after the check (DNS rebinding) cannot
    send the key to a private address. The connection keeps the host
    name: the ``Host`` header, and the TLS server name and certificate
    check of ``HTTPSConnection``.

    Raises:
        addresses.UnsafeEndpoint: An address is refused, or the host
            does not resolve.

    """
    targets = addresses.resolve(host, connection.port)

    def create_connection(
        address: tuple[str, int], *args: typing.Any
    ) -> socket.socket:
        error: OSError | None = None
        for target in targets:
            try:
                return socket.create_connection((target, address[1]), *args)
            except OSError as exc:
                error = exc
        raise error or OSError(f'No address for {host}')

    # The connection opens its socket with this function (http.client).
    connection._create_connection = create_connection  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]


def start(  # noqa: PLR0913 - keyword-only inputs
    upstream: str,
    key: typing.Callable[[], Credential],
    *,
    litellm: bool = False,
    meter: Meter | None = None,
    allowed: typing.Callable[[], bool] | None = None,
    refresh: typing.Callable[[str], None] | None = None,
    allow_private: bool = False,
) -> str:
    """Start the proxy in a daemon thread. Return its base URL.

    ``key`` returns the current credential. ``litellm``: the upstream
    is a LiteLLM gateway, which also takes the key as a bearer token.
    ``refresh(failed)`` (proxy thread) replaces the credential after a
    ``401``; it returns when the new credential is in place or the
    refresh failed. Without ``allow_private``, each upstream connection
    goes only to a checked public address (:func:`_pin`).
    """
    server = _Server(
        upstream,
        key,
        litellm=litellm,
        meter=meter,
        allowed=allowed,
        refresh=refresh,
        allow_private=allow_private,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    return f'http://{host!s}:{port}'
