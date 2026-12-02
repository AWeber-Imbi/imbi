"""Tests for the outbound rules of workflow HTTP request steps."""

import typing
import unittest

import httpx

from imbi.api.workflows import http_calls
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

    def test_invalid_urls(self) -> None:
        for url in ('ftp://example.com/x', '/relative', 'https://', 'a b'):
            with self.subTest(url=url):
                with self.assertRaises(http_calls.CallError) as ctx:
                    http_calls.target(url, secret=False)
                self.assertEqual(ctx.exception.code, 'invalid_url')


class SendTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.response = httpx.Response(
            200, json={'body': 'verbatim'}, headers={'X-Id': '1'}
        )

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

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
            output,
            {
                'status': 200,
                'headers': {
                    'content-length': '19',
                    'content-type': 'application/json',
                    'x-id': '1',
                },
                'json': {'body': 'verbatim'},
                'text': None,
            },
        )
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

    async def test_redirect_is_not_followed(self) -> None:
        self.response = httpx.Response(
            302, headers={'Location': 'https://evil.example.com/'}
        )
        output = await self._send()
        self.assertEqual(output['status'], 302)
        self.assertEqual(len(self.requests), 1)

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

    async def test_transport_errors(self) -> None:
        for error, code, retry in (
            (httpx.ConnectError('refused'), 'http_transport_error', True),
            (httpx.ReadTimeout('slow'), 'http_timeout', True),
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
        for url in ('http://127.0.0.1:9/', 'http://10.0.0.1:9/'):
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
        with self.assertRaises(http_calls.CallError) as ctx:
            await http_calls.send(
                _request(url='http://127.0.0.1:9/'),
                httpx.URL('http://127.0.0.1:9/'),
                timeout=5,
                allow_private=True,
            )
        self.assertEqual(ctx.exception.code, 'http_transport_error')
