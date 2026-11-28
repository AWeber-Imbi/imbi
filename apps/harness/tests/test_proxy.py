import asyncio
import concurrent.futures
import contextlib
import datetime
import http.client
import http.server
import json
import pathlib
import secrets
import socket
import tempfile
import threading
import time
import typing
import unittest
import unittest.mock
import urllib.error
import urllib.request

import claude_agent_sdk as sdk

from imbi.harness import addresses, proxy

REAL = proxy.Credential('real-key')


class _Upstream(http.server.BaseHTTPRequestHandler):
    seen: typing.ClassVar[list[str]] = []
    seen_headers: typing.ClassVar[list[set[str]]] = []

    def log_message(self, format: str, *args: typing.Any) -> None:
        pass

    def do_GET(self) -> None:
        self.seen.append(f'GET {self.path}')
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        self.seen.append(f'POST {self.path}')
        self.seen_headers.append({k.lower() for k in self.headers})
        length = int(self.headers['Content-Length'])
        body = json.dumps(
            {
                'path': self.path,
                'headers': {k.lower(): v for k, v in self.headers.items()},
                'body': self.rfile.read(length).decode(),
            }
        ).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'X-Upstream-Hop, close')
        self.send_header('X-Upstream-Hop', '1')
        self.send_header('X-Upstream-End', '1')
        self.end_headers()
        self.wfile.write(body)


class PinningTestCase(unittest.TestCase):
    """Each upstream connection goes only to a checked address of the
    host, from one lookup (DNS rebinding), unless private addresses are
    allowed."""

    HOST = 'gw.example.test'

    def setUp(self) -> None:
        _Upstream.seen = []
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        self.port = upstream.server_address[1]
        self.answers: list[str] = []
        real = socket.getaddrinfo

        def resolve(
            host: str, *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            if host != self.HOST:
                return real(host, *args, **kwargs)
            address = (
                self.answers.pop(0)
                if len(self.answers) > 1
                else self.answers[0]
            )
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    '',
                    (address, self.port),
                )
            ]

        patcher = unittest.mock.patch('socket.getaddrinfo', resolve)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, allow_private: bool) -> int:
        url = proxy.start(
            f'http://{self.HOST}:{self.port}',
            lambda: REAL,
            allow_private=allow_private,
        )
        request = urllib.request.Request(f'{url}/v1/messages', data=b'{}')
        try:
            with urllib.request.urlopen(request) as response:
                return response.status
        except urllib.error.HTTPError as err:
            with err:
                return err.code

    def test_a_private_address_is_refused(self) -> None:
        self.answers = ['127.0.0.1']
        self.assertEqual(self.post(allow_private=False), 502)
        self.assertEqual(_Upstream.seen, [])

    def test_a_rebound_answer_does_not_reach_the_private_address(
        self,
    ) -> None:
        """The check sees a public address; a second lookup would see a
        private one. The connection uses the checked address only, so it
        never opens a connection to the private address."""
        self.answers = ['203.0.113.0', '127.0.0.1']
        connected: list[tuple[str, int]] = []
        real = socket.create_connection

        def create_connection(
            address: tuple[str, int], *args: typing.Any
        ) -> socket.socket:
            # Fake only the proxy's upstream connection; the test client
            # still connects to the proxy itself.
            if address[1] != self.port:
                return real(address, *args)
            connected.append(address)
            raise OSError('test: no connection')

        with (
            unittest.mock.patch(
                'imbi.harness.addresses.checked',
                lambda _host, found: [found[0][4][0]],
            ),
            unittest.mock.patch('socket.create_connection', create_connection),
            contextlib.suppress(OSError),
        ):
            self.post(allow_private=False)
        self.assertEqual(connected, [('203.0.113.0', self.port)])
        self.assertEqual(_Upstream.seen, [])

    def test_the_setting_allows_a_private_address(self) -> None:
        self.answers = ['127.0.0.1']
        self.assertEqual(self.post(allow_private=True), 200)
        self.assertEqual(_Upstream.seen, ['POST /v1/messages'])


class ProxyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _Upstream.seen = []
        _Upstream.seen_headers = []
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        host, port = upstream.server_address[:2]
        # The test upstream is on loopback.
        self.url = proxy.start(
            f'http://{host!s}:{port}', lambda: REAL, allow_private=True
        )
        self.host, self.port = self.url.removeprefix('http://').split(':')

    def raw(
        self,
        method: str,
        target: str,
        body: bytes | None = b'{}',
        headers: dict[str, str] | None = None,
    ) -> int:
        """Send a request target as is, with no client normalization."""
        connection = http.client.HTTPConnection(self.host, int(self.port))
        self.addCleanup(connection.close)
        connection.putrequest(method, target, skip_accept_encoding=True)
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        if body is not None and 'Transfer-Encoding' not in (headers or {}):
            connection.putheader('Content-Length', str(len(body)))
        connection.endheaders(body)
        return connection.getresponse().status

    def test_puts_the_real_key_on_the_request(self) -> None:
        request = urllib.request.Request(
            f'{self.url}/v1/messages?beta=true',
            data=b'{"model": "m"}',
            headers={
                'x-api-key': 'placeholder',
                'Authorization': 'Bearer placeholder',
                'anthropic-beta': 'b1',
                'Accept-Encoding': 'gzip',
            },
        )
        with urllib.request.urlopen(request) as response:
            seen = json.loads(response.read())
        self.assertEqual(seen['path'], '/v1/messages?beta=true')
        self.assertEqual(seen['body'], '{"model": "m"}')
        headers = seen['headers']
        self.assertEqual(headers['x-api-key'], 'real-key')
        self.assertEqual(headers['anthropic-beta'], 'b1')
        self.assertNotIn('authorization', headers)
        self.assertNotEqual(headers.get('accept-encoding'), 'gzip')

    def test_forwards_only_the_checked_path_and_query(self) -> None:
        self.assertEqual(self.raw('POST', '/v1/messages?beta=true'), 200)
        self.assertEqual(_Upstream.seen, ['POST /v1/messages?beta=true'])

    def test_body_over_the_limit_is_not_read(self) -> None:
        status = self.raw(
            'POST',
            '/v1/messages',
            None,
            {'Content-Length': str(proxy.MAX_BODY + 1)},
        )
        self.assertEqual(status, 413)
        self.assertEqual(_Upstream.seen, [])

    def test_connection_nominated_headers_are_dropped(self) -> None:
        connection = http.client.HTTPConnection(self.host, int(self.port))
        self.addCleanup(connection.close)
        connection.request(
            'POST',
            '/v1/messages',
            body=b'{}',
            headers={'Connection': 'X-Client-Hop', 'X-Client-Hop': '1'},
        )
        response = connection.getresponse()
        response.read()
        self.assertEqual(response.status, 200)
        (sent,) = _Upstream.seen_headers
        self.assertNotIn('x-client-hop', sent)
        self.assertIsNone(response.getheader('X-Upstream-Hop'))
        self.assertEqual(response.getheader('X-Upstream-End'), '1')

    def test_count_tokens_goes_upstream(self) -> None:
        self.assertEqual(self.raw('POST', '/v1/messages/count_tokens'), 200)
        self.assertEqual(_Upstream.seen, ['POST /v1/messages/count_tokens'])

    def test_hello_is_answered_locally(self) -> None:
        self.assertEqual(self.raw('HEAD', '/api/hello', None), 200)
        self.assertEqual(_Upstream.seen, [])

    def test_other_requests_never_go_upstream(self) -> None:
        cases = [
            ('GET', '/v1/models', None, {}, 404),
            ('HEAD', '/v1/models', None, {}, 404),
            ('POST', '/v1/files', b'{}', {}, 404),
            ('POST', '/v1/messages/../files', b'{}', {}, 404),
            ('POST', '/v1/messages/%2e%2e/files', b'{}', {}, 404),
            ('POST', 'http://evil.test/v1/messages', b'{}', {}, 404),
            ('POST', '//evil.test/v1/messages', b'{}', {}, 404),
            ('POST', '/v1/messages#/../../v1/files', b'{}', {}, 404),
            ('POST', '/v1/messages?x=1#frag', b'{}', {}, 404),
            ('POST', '/v1/messages?beta=../../v1/files', b'{}', {}, 404),
            ('POST', '/v1/messages?p=/v1/files', b'{}', {}, 404),
            ('POST', '/v1/messages?p=a\\b', b'{}', {}, 404),
            (
                'POST',
                '/v1/messages',
                b'2\r\n{}\r\n0\r\n\r\n',
                {'Transfer-Encoding': 'chunked'},
                411,
            ),
            ('POST', '/v1/messages', None, {}, 411),
            ('DELETE', '/v1/messages', None, {}, 501),
        ]
        for method, target, body, headers, status in cases:
            with self.subTest(method=method, target=target):
                self.assertEqual(
                    self.raw(method, target, body, headers), status
                )
        self.assertEqual(_Upstream.seen, [])


def _sse(*events: dict[str, typing.Any]) -> bytes:
    return b''.join(
        f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n'.encode()
        for e in events
    )


class _Model(http.server.BaseHTTPRequestHandler):
    """An Anthropic Messages API that streams one reply, or returns JSON."""

    calls: typing.ClassVar[list[dict[str, str]]] = []

    def log_message(self, format: str, *args: typing.Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append({k.lower(): v for k, v in self.headers.items()})
        if self.headers.get('Authorization') == 'Bearer old-token':
            self.send_response(401)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path.startswith('/v1/messages/count_tokens'):
            data, kind = b'{"input_tokens": 3}', 'application/json'
        elif body.get('stream'):
            kind = 'text/event-stream'
            data = _sse(
                {
                    'type': 'message_start',
                    'message': {
                        'id': 'msg_stream',
                        'model': 'claude-x-20260101',
                        'usage': {
                            'input_tokens': 100,
                            'cache_read_input_tokens': 7,
                            'cache_creation_input_tokens': None,
                            'output_tokens': 1,
                        },
                    },
                },
                {'type': 'content_block_delta', 'delta': {'text': 'hi'}},
                {'type': 'message_delta', 'usage': {'output_tokens': 42}},
                {'type': 'message_stop'},
            )
        else:
            kind = 'application/json'
            data = json.dumps(
                {
                    'id': 'msg_json',
                    'model': 'claude-y',
                    'usage': {'input_tokens': 5, 'output_tokens': 6},
                }
            ).encode()
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class MeterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _Model.calls = []
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Model)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        host, port = upstream.server_address[:2]
        self.upstream = f'http://{host!s}:{port}'
        self.metered: list[tuple[str, dict[str, typing.Any], str | None]] = []
        self.budget = True

    def start(self, **kwargs: typing.Any) -> str:
        kwargs.setdefault('allow_private', True)
        return proxy.start(
            self.upstream,
            kwargs.pop('key', lambda: REAL),
            meter=lambda *call: self.metered.append(call),
            allowed=lambda: self.budget,
            **kwargs,
        )

    def post(
        self, url: str, body: dict[str, typing.Any], path: str = '/v1/messages'
    ) -> tuple[int, bytes]:
        request = urllib.request.Request(
            url + path, data=json.dumps(body).encode()
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read()

    def test_stream_usage(self) -> None:
        status, data = self.post(self.start(), {'model': 'm', 'stream': True})
        self.assertEqual(status, 200)
        self.assertIn(b'message_stop', data)
        self.assertEqual(
            self.metered,
            [
                (
                    'claude-x-20260101',
                    {
                        'input_tokens': 100,
                        'cache_read_input_tokens': 7,
                        'output_tokens': 42,
                    },
                    'msg_stream',
                )
            ],
        )

    def test_concurrent_calls_overshoot_by_one_call_at_most(self) -> None:
        def meter(
            model: str, usage: dict[str, typing.Any], message_id: str | None
        ) -> None:
            # A slow usage report that spends the budget.
            time.sleep(0.3)
            self.metered.append((model, usage, message_id))
            self.budget = False

        url = proxy.start(
            self.upstream,
            lambda: REAL,
            meter=meter,
            allowed=lambda: self.budget,
            allow_private=True,
        )
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            statuses = sorted(
                pool.map(lambda _: self.post(url, {'model': 'm'})[0], range(2))
            )
        self.assertEqual(statuses, [200, 400])
        self.assertEqual(len(_Model.calls), 1)
        self.assertEqual(len(self.metered), 1)

    def test_json_usage(self) -> None:
        self.post(self.start(), {'model': 'm'})
        self.assertEqual(
            self.metered,
            [
                (
                    'claude-y',
                    {'input_tokens': 5, 'output_tokens': 6},
                    'msg_json',
                )
            ],
        )

    def test_count_tokens_is_not_metered(self) -> None:
        self.budget = False
        status, _ = self.post(
            self.start(), {'model': 'm'}, '/v1/messages/count_tokens'
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.metered, [])

    def test_spent_budget_refuses_with_no_upstream_call(self) -> None:
        self.budget = False
        status, data = self.post(self.start(), {'model': 'm'})
        self.assertEqual(status, 400)
        self.assertIn(b'budget', data)
        self.assertEqual(_Model.calls, [])
        self.assertEqual(self.metered, [])

    def test_litellm_gets_a_bearer_key(self) -> None:
        self.post(self.start(litellm=True), {'model': 'm'})
        (headers,) = _Model.calls
        self.assertEqual(headers['authorization'], 'Bearer real-key')
        self.assertEqual(headers['x-api-key'], 'real-key')

    def test_anthropic_gets_no_bearer(self) -> None:
        self.post(self.start(), {'model': 'm'})
        (headers,) = _Model.calls
        self.assertNotIn('authorization', headers)

    def test_access_token_goes_in_bearer_only(self) -> None:
        token = proxy.Credential(
            'sk-ant-oat01-t', datetime.datetime.now(datetime.UTC), bearer=True
        )
        self.post(self.start(key=lambda: token), {'model': 'm'})
        (headers,) = _Model.calls
        self.assertEqual(headers['authorization'], 'Bearer sk-ant-oat01-t')
        self.assertNotIn('x-api-key', headers)
        self.assertEqual(headers['anthropic-beta'], 'oauth-2025-04-20')

    def test_access_token_keeps_the_client_betas(self) -> None:
        token = proxy.Credential('t', None, bearer=True)
        url = self.start(key=lambda: token)
        for path in ('/v1/messages', '/v1/messages/count_tokens'):
            request = urllib.request.Request(
                url + path,
                data=b'{"model": "m"}',
                headers={'anthropic-beta': 'a-1, oauth-2025-04-20,b-2'},
            )
            with urllib.request.urlopen(request) as response:
                response.read()
        self.assertEqual(
            [headers['anthropic-beta'] for headers in _Model.calls],
            ['a-1,oauth-2025-04-20,b-2'] * 2,
        )

    def test_api_key_gets_no_beta(self) -> None:
        self.post(self.start(), {'model': 'm'})
        (headers,) = _Model.calls
        self.assertNotIn('anthropic-beta', headers)

    def test_401_refreshes_and_sends_again_once(self) -> None:
        expires = datetime.datetime.now(datetime.UTC)
        current = [proxy.Credential('old-token', expires, bearer=True)]
        failed: list[str] = []

        def refresh(token: str) -> None:
            failed.append(token)
            current[0] = proxy.Credential('new-token', expires, bearer=True)

        status, _ = self.post(
            self.start(key=lambda: current[0], refresh=refresh),
            {'model': 'm', 'stream': True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(failed, ['old-token'])
        self.assertEqual(
            [h['authorization'] for h in _Model.calls],
            ['Bearer old-token', 'Bearer new-token'],
        )
        self.assertEqual(len(self.metered), 1)

    def test_a_refused_address_on_the_401_retry_is_a_502(self) -> None:
        """The retry resolves the host again. A refused address then
        gets the same 502 as on the first call."""
        expires = datetime.datetime.now(datetime.UTC)
        current = [proxy.Credential('old-token', expires, bearer=True)]

        def refresh(_token: str) -> None:
            current[0] = proxy.Credential('new-token', expires, bearer=True)

        pins: list[Exception | None] = [
            None,
            addresses.UnsafeEndpoint('test: refused'),
        ]

        def pin(*_: object) -> None:
            if (error := pins.pop(0)) is not None:
                raise error

        url = self.start(
            key=lambda: current[0], refresh=refresh, allow_private=False
        )
        with unittest.mock.patch('imbi.harness.proxy._pin', pin):
            status, _ = self.post(url, {'model': 'm'})
        self.assertEqual(status, 502)
        self.assertEqual(
            [h['authorization'] for h in _Model.calls], ['Bearer old-token']
        )
        self.assertEqual(self.metered, [])

    def test_401_with_no_new_token_goes_to_the_client(self) -> None:
        token = proxy.Credential(
            'old-token', datetime.datetime.now(datetime.UTC), bearer=True
        )
        refresh = unittest.mock.Mock()
        status, _ = self.post(
            self.start(key=lambda: token, refresh=refresh), {'model': 'm'}
        )
        self.assertEqual(status, 401)
        refresh.assert_called_once_with('old-token')
        self.assertEqual(len(_Model.calls), 1)
        self.assertEqual(self.metered, [])


class _Replies(http.server.BaseHTTPRequestHandler):
    """A Messages API whose replies each have a new message id and a
    text that names it."""

    served: typing.ClassVar[list[str]] = []

    def log_message(self, format: str, *args: typing.Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.startswith('/v1/messages/count_tokens'):
            data, kind = b'{"input_tokens": 3}', 'application/json'
        else:
            message_id = f'msg_{secrets.token_hex(8)}'
            self.served.append(message_id)
            data, kind = _reply(body, message_id)
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _reply(body: dict[str, typing.Any], message_id: str) -> tuple[bytes, str]:
    message = {
        'id': message_id,
        'type': 'message',
        'role': 'assistant',
        'model': body.get('model') or 'claude-x',
        'content': [],
        'stop_reason': None,
        'stop_sequence': None,
        'usage': {'input_tokens': 10, 'output_tokens': 1},
    }
    text = f'reply {message_id}'
    if not body.get('stream'):
        return json.dumps(
            {
                **message,
                'content': [{'type': 'text', 'text': text}],
                'stop_reason': 'end_turn',
            }
        ).encode(), 'application/json'
    return _sse(
        {'type': 'message_start', 'message': message},
        {
            'type': 'content_block_start',
            'index': 0,
            'content_block': {'type': 'text', 'text': ''},
        },
        {
            'type': 'content_block_delta',
            'index': 0,
            'delta': {'type': 'text_delta', 'text': text},
        },
        {'type': 'content_block_stop', 'index': 0},
        {
            'type': 'message_delta',
            'delta': {'stop_reason': 'end_turn', 'stop_sequence': None},
            'usage': {'output_tokens': 5},
        },
        {'type': 'message_stop'},
    ), 'text/event-stream'


@unittest.skipUnless(
    (pathlib.Path(sdk.__file__).parent / '_bundled' / 'claude').exists(),
    'the SDK wheel has no bundled CLI',
)
class MessageIdTestCase(unittest.IsolatedAsyncioTestCase):
    """The real CLI and SDK, through the proxy, to a fake upstream."""

    async def test_sdk_message_id_is_the_api_message_id(self) -> None:
        _Replies.served = []
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Replies)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        host, port = upstream.server_address[:2]
        metered: list[str | None] = []
        url = proxy.start(
            f'http://{host!s}:{port}',
            lambda: REAL,
            meter=lambda _model, _usage, message_id: metered.append(
                message_id
            ),
            allow_private=True,
        )
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        options = sdk.ClaudeAgentOptions(
            env={
                'ANTHROPIC_BASE_URL': url,
                'ANTHROPIC_API_KEY': 'placeholder',
                'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
                'HOME': home.name,
                'CLAUDE_CONFIG_DIR': f'{home.name}/.claude',
            },
            cwd=home.name,
            max_turns=1,
            tools=[],
        )
        replies: list[sdk.AssistantMessage] = []
        async with asyncio.timeout(120):
            async for message in sdk.query(prompt='hi', options=options):
                if isinstance(message, sdk.AssistantMessage):
                    replies.append(message)
        self.assertTrue(replies)
        for reply in replies:
            (block,) = reply.content
            assert isinstance(block, sdk.TextBlock)
            self.assertIn(reply.message_id, _Replies.served)
            self.assertEqual(block.text, f'reply {reply.message_id}')
            self.assertIn(reply.message_id, metered)
        self.assertEqual(metered, _Replies.served)


class UsageTestCase(unittest.TestCase):
    def test_message_id_from_the_stream(self) -> None:
        usage = proxy._Usage(b'{}', True)
        usage.feed(
            _sse(
                {'type': 'message_start', 'message': {'id': 'msg_1'}},
                {'type': 'message_delta', 'usage': {'output_tokens': 1}},
            )
        )
        usage.finish()
        self.assertEqual(usage.message_id, 'msg_1')

    def test_no_message_id(self) -> None:
        for raw in (b'{}', b'{"id": ""}', b'{"id": 5}'):
            with self.subTest(raw=raw):
                usage = proxy._Usage(b'{}', False)
                usage.feed(raw)
                usage.finish()
                self.assertIsNone(usage.message_id)

    def test_bad_request_body_and_bad_events(self) -> None:
        usage = proxy._Usage(b'not json', True)
        usage.feed(b'data: {broken\n\ndata: [1]\n\n')
        usage.finish()
        self.assertEqual((usage.model, usage.counts), ('', {}))

    def test_json_body_over_the_limit_is_not_read(self) -> None:
        usage = proxy._Usage(b'{"model": "m"}', False)
        with unittest.mock.patch.object(proxy, '_JSON_LIMIT', 4):
            usage.feed(b'{"usage": {"input_tokens": 1}}')
        usage.finish()
        self.assertEqual((usage.model, usage.counts), ('m', {}))
