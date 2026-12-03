"""Tests for the outbound rules of workflow HTTP request steps."""

import asyncio
import typing
import unittest
import urllib.parse
from collections import abc
from unittest import mock

import httpx

from imbi.api.workflows import http_calls
from imbi.common.llm import drivers
from imbi.common.workflows.registry import http

SECRET = b'ghs_secret-value'


def _request(**changes: typing.Any) -> http_calls.Request:
    values: dict[str, typing.Any] = {
        'method': 'GET',
        'url': 'https://api.example.com/items',
        'headers': {},
        'query': {},
    } | changes
    return http_calls.Request(**values)


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> abc.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def streamed(response: httpx.Response) -> httpx.Response:
    """``response`` with a body that is not read yet, as a network
    transport returns it: the step reads the raw stream."""
    return httpx.Response(
        response.status_code,
        headers=response.headers,
        stream=_Chunks(response.content),
    )


class TargetTestCase(unittest.TestCase):
    def test_lower_cases_the_host(self) -> None:
        self.assertEqual(
            http_calls.target('https://API.Example.com/x', secret=True).host,
            'api.example.com',
        )

    def test_secret_needs_https(self) -> None:
        with self.assertRaises(http_calls.CallError) as ctx:
            http_calls.target('http://api.example.com/x', secret=True)
        self.assertEqual(ctx.exception.code, 'https_required')
        http_calls.target('http://api.example.com/x', secret=False)

    def test_secret_needs_port_443(self) -> None:
        with self.assertRaises(http_calls.CallError) as ctx:
            http_calls.target('https://api.example.com:8443/x', secret=True)
        self.assertEqual(ctx.exception.code, 'https_required')
        http_calls.target('https://api.example.com:443/x', secret=True)
        http_calls.target('https://api.example.com:8443/x', secret=False)

    def test_invalid_urls(self) -> None:
        for url in (
            'ftp://example.com/x',
            '/relative',
            'https://',
            'a b',
            'https://user:pass@api.example.com/',
            'https://user@api.example.com/',
        ):
            with self.subTest(url=url):
                with self.assertRaises(http_calls.CallError) as ctx:
                    http_calls.target(url, secret=False)
                self.assertEqual(ctx.exception.code, 'invalid_url')


class HeadersTestCase(unittest.TestCase):
    def test_reserved_headers_are_refused(self) -> None:
        for name in (
            'Host',
            'content-length',
            'Transfer-Encoding',
            'CONNECTION',
            'Accept-Encoding',
        ):
            with self.subTest(name=name):
                with self.assertRaises(http_calls.CallError) as ctx:
                    http_calls.request_headers({name: 'x'}, None)
                self.assertEqual(ctx.exception.code, 'header_not_allowed')

    def test_secret_header_is_refused_in_any_case(self) -> None:
        with self.assertRaises(http_calls.CallError) as ctx:
            http_calls.request_headers(
                {'authorization': 'Bearer other'},
                ('Authorization', 'Bearer ', SECRET),
            )
        self.assertEqual(ctx.exception.code, 'header_not_allowed')

    def test_identity_encoding_is_asked_for(self) -> None:
        self.assertEqual(
            http_calls.request_headers({'Accept': 'text/plain'}, None),
            {'Accept': 'text/plain', 'Accept-Encoding': 'identity'},
        )


class SendTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.response = httpx.Response(
            200, json={'body': 'verbatim'}, headers={'X-Id': '1'}
        )

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.response.stream, _Chunks):
            return self.response
        return streamed(self.response)

    async def _send(
        self,
        request: http_calls.Request | None = None,
        *,
        secret: tuple[str, str, bytes] | None = None,
    ) -> dict[str, typing.Any]:
        request = request or _request()
        return await http_calls.send(
            request,
            http_calls.target(request.url, secret=secret is not None),
            timeout=5,
            allow_private=False,
            secret=secret,
            transport=httpx.MockTransport(self._handler),
        )

    async def test_json_response(self) -> None:
        output = await self._send(
            _request(
                method='POST',
                headers={'Accept': 'application/json'},
                query={'page': '2'},
                body={'a': 1},
            )
        )
        self.assertEqual(
            (output['status'], output['json'], output['text']),
            (200, {'body': 'verbatim'}, None),
        )
        self.assertEqual(
            set(output['headers']),
            {'content-length', 'content-type', 'x-id'},
        )
        self.assertEqual(output['headers']['x-id'], '1')
        sent = self.requests[0]
        self.assertEqual(str(sent.url), 'https://api.example.com/items?page=2')
        self.assertEqual(sent.headers['accept'], 'application/json')
        self.assertEqual(sent.content, b'{"a":1}')

    async def test_text_response(self) -> None:
        self.response = httpx.Response(200, text='plain\x00text')
        output = await self._send(_request(method='POST', body='hello'))
        self.assertEqual(
            (output['json'], output['text']), (None, 'plain�text')
        )
        self.assertEqual(self.requests[0].content, b'hello')

    async def test_secret_goes_only_in_its_header(self) -> None:
        await self._send(secret=('Authorization', 'Bearer ', SECRET))
        sent = self.requests[0]
        self.assertEqual(
            sent.headers['authorization'], 'Bearer ' + SECRET.decode()
        )
        self.assertNotIn(SECRET, str(sent.url).encode())
        self.assertNotIn(SECRET, sent.content)

    async def test_echoed_secret_is_redacted(self) -> None:
        self.response = httpx.Response(
            200,
            json={'token': SECRET.decode()},
            headers={'X-Echo': f'token {SECRET.decode()}'},
        )
        output = await self._send(secret=('Authorization', '', SECRET))
        self.assertEqual(output['json'], {'token': http_calls.REDACTED})
        self.assertEqual(
            output['headers']['x-echo'], f'token {http_calls.REDACTED}'
        )

    async def test_escaped_echoes_are_redacted(self) -> None:
        text = 'ghs/secret"value'
        for name, echo in (
            ('quote', 'ghs/secret\\"value'),
            ('slash', 'ghs\\/secret\\"value'),
            ('unicode', ''.join(f'\\u{ord(c):04x}' for c in text)),
        ):
            with self.subTest(form=name):
                self.response = httpx.Response(
                    200,
                    content=f'{{"t": "{echo}"}}'.encode(),
                    headers={'Content-Type': 'application/json'},
                )
                output = await self._send(
                    secret=('Authorization', '', text.encode())
                )
                self.assertEqual(output['json'], {'t': http_calls.REDACTED})

    async def test_secret_split_across_chunks_is_redacted(self) -> None:
        self.response = httpx.Response(
            200,
            stream=_Chunks(b'{"t": "ghs_sec', b'ret-value"}'),
            headers={'Content-Type': 'application/json'},
        )
        output = await self._send(secret=('Authorization', '', SECRET))
        self.assertEqual(output['json'], {'t': http_calls.REDACTED})

    async def test_secret_in_a_json_key_is_redacted(self) -> None:
        self.response = httpx.Response(
            200, json={SECRET.decode(): 1, 'list': [SECRET.decode()]}
        )
        output = await self._send(secret=('Authorization', '', SECRET))
        self.assertEqual(
            output['json'],
            {http_calls.REDACTED: 1, 'list': [http_calls.REDACTED]},
        )

    async def test_percent_encoded_secret_in_a_header_is_redacted(
        self,
    ) -> None:
        secret = b'ghs secret/+value'
        for encoded in (
            urllib.parse.quote(secret.decode(), safe=''),
            urllib.parse.quote_plus(secret.decode(), safe=''),
        ):
            with self.subTest(encoded=encoded):
                self.response = httpx.Response(
                    302,
                    headers={'Location': f'https://x.example/?t={encoded}'},
                )
                output = await self._send(secret=('Authorization', '', secret))
                self.assertEqual(
                    output['headers']['location'],
                    f'https://x.example/?t={http_calls.REDACTED}',
                )

    async def test_redirect_is_not_followed(self) -> None:
        self.response = httpx.Response(
            302, headers={'Location': 'https://evil.example.com/'}
        )
        output = await self._send()
        self.assertEqual(output['status'], 302)
        self.assertEqual(len(self.requests), 1)

    async def test_redirect_with_an_invalid_location_is_the_response(
        self,
    ) -> None:
        self.response = httpx.Response(
            302, headers={'Location': 'https://example.com:port/'}
        )
        output = await self._send()
        self.assertEqual(
            (output['status'], output['headers']['location']),
            (302, 'https://example.com:port/'),
        )
        self.assertEqual(len(self.requests), 1)

    async def test_header_named_with_the_secret_is_left_out(self) -> None:
        self.response = httpx.Response(
            200,
            headers={f'X-{SECRET.decode()}': '1', 'X-Id': '2'},
        )
        output = await self._send(secret=('Authorization', '', SECRET))
        self.assertEqual(output['headers']['x-id'], '2')
        self.assertFalse(
            any(SECRET.decode() in name for name in output['headers'])
        )

    async def test_header_named_with_the_secret_in_any_case_is_left_out(
        self,
    ) -> None:
        for secret, name in (
            (b'GHS_Secret-Value', 'x-ghs_secret-value'),
            (b'ghs/secret', 'x-ghs%2fsecret'),
        ):
            with self.subTest(name=name):
                self.response = httpx.Response(
                    200, headers={name: '1', 'X-Id': '2'}
                )
                output = await self._send(secret=('Authorization', '', secret))
                self.assertEqual(output['headers'], {'x-id': '2'})

    async def test_url_query_is_sent_unchanged_without_parameters(
        self,
    ) -> None:
        url = 'https://api.example.com/items?q=a%20b'
        await self._send(_request(url=url))
        self.assertEqual(str(self.requests[0].url), url)

    async def test_response_size_cap(self) -> None:
        self.response = httpx.Response(
            200, content=b'x' * (http.MAX_RESPONSE_BYTES + 1)
        )
        with self.assertRaises(http_calls.CallError) as ctx:
            await self._send()
        self.assertEqual(
            (ctx.exception.code, ctx.exception.retry),
            ('response_too_large', False),
        )
        self.response = httpx.Response(
            200, content=b'x' * http.MAX_RESPONSE_BYTES
        )
        output = await self._send()
        self.assertEqual(len(output['text']), http.MAX_RESPONSE_BYTES)

    async def test_header_that_is_not_ascii_is_refused(self) -> None:
        with self.assertRaises(http_calls.CallError) as ctx:
            await self._send(secret=('Authorization', '', 'é'.encode()))
        self.assertEqual(ctx.exception.code, 'invalid_request')
        self.assertEqual(self.requests, [])

    async def test_compressed_response_is_refused(self) -> None:
        self.response = httpx.Response(
            200, content=b'\x1f\x8b', headers={'Content-Encoding': 'gzip'}
        )
        with self.assertRaises(http_calls.CallError) as ctx:
            await self._send()
        self.assertEqual(
            (ctx.exception.code, ctx.exception.retry),
            ('response_encoded', False),
        )

    async def test_overall_timeout(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5)
            return self.response

        with self.assertRaises(http_calls.CallError) as ctx:
            await http_calls.send(
                _request(),
                httpx.URL('https://api.example.com/'),
                timeout=0.01,
                allow_private=False,
                transport=httpx.MockTransport(handler),
            )
        self.assertEqual(
            (ctx.exception.code, ctx.exception.retry), ('http_timeout', True)
        )

    async def test_transport_errors(self) -> None:
        for error, code, retry in (
            (httpx.ConnectError('refused'), 'http_transport_error', True),
            (httpx.ReadTimeout('slow'), 'http_timeout', True),
            (httpx.LocalProtocolError('bad'), 'invalid_request', False),
        ):

            def handler(
                request: httpx.Request, error: Exception = error
            ) -> httpx.Response:
                raise error

            with self.subTest(code=code):
                with self.assertRaises(http_calls.CallError) as ctx:
                    await http_calls.send(
                        _request(),
                        httpx.URL('https://api.example.com/'),
                        timeout=5,
                        allow_private=False,
                        transport=httpx.MockTransport(handler),
                    )
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.retry), (code, retry)
                )

    async def test_private_address_is_refused(self) -> None:
        for url in (
            'http://127.0.0.1:9/',
            'http://10.0.0.1:9/',
            'http://localhost:9/',
            'http://[::ffff:127.0.0.1]:9/',
        ):
            with self.subTest(url=url):
                with self.assertRaises(http_calls.CallError) as ctx:
                    await http_calls.send(
                        _request(url=url),
                        httpx.URL(url),
                        timeout=5,
                        allow_private=False,
                    )
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.retry),
                    ('address_not_allowed', False),
                )

    async def test_private_address_is_allowed_by_the_setting(self) -> None:
        transport = httpx.MockTransport(self._handler)
        with mock.patch.object(
            drivers, 'pinned_transport', return_value=transport
        ) as pinned:
            output = await http_calls.send(
                _request(url='http://127.0.0.1:9/'),
                httpx.URL('http://127.0.0.1:9/'),
                timeout=5,
                allow_private=True,
            )
        pinned.assert_called_once_with(allow_private=True)
        self.assertEqual(output['status'], 200)
