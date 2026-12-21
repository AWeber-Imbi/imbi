import asyncio
import typing
import unittest

import httpx
import pydantic

from imbi.common.api import credentials


class ClientCredentialsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.responses: list[httpx.Response] = []
        self.sent: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.responses.pop(0)

    def make(
        self, client: httpx.AsyncClient, secret: str | None = 'shh'
    ) -> credentials.ClientCredentials:
        return credentials.ClientCredentials(
            client,
            'http://api',
            'client',
            pydantic.SecretStr(secret) if secret else None,
            'IMBI_TEST_SA',
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    async def test_the_token_is_kept_until_invalidated(self) -> None:
        self.responses = [
            httpx.Response(200, json={'access_token': 'a', 'expires_in': 900}),
            httpx.Response(200, json={'access_token': 'b', 'expires_in': 900}),
        ]
        async with self.client() as client:
            creds = self.make(client)
            self.assertEqual(await creds.token(), 'a')
            self.assertEqual(await creds.token(), 'a')
            creds.invalidate()
            self.assertEqual(await creds.token(), 'b')
        self.assertEqual(len(self.sent), 2)
        self.assertIn(b'client_secret=shh', self.sent[0].content)
        self.assertIsNotNone(creds.responded_at)

    async def test_concurrent_callers_make_one_request(self) -> None:
        release = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            # Keep the request open until every caller has started.
            await release.wait()
            return httpx.Response(200, json={'access_token': 'a'})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            creds = self.make(client)
            calls = asyncio.gather(*(creds.token() for _ in range(5)))
            await asyncio.sleep(0)
            release.set()
            tokens = await calls
        self.assertEqual(tokens, ['a'] * 5)
        self.assertEqual(len(self.sent), 1)

    async def test_a_token_inside_the_margin_is_refreshed(self) -> None:
        self.responses = [
            httpx.Response(200, json={'access_token': 'a', 'expires_in': 30}),
            httpx.Response(200, json={'access_token': 'b', 'expires_in': 900}),
        ]
        async with self.client() as client:
            creds = self.make(client)
            self.assertEqual(await creds.token(), 'a')
            self.assertEqual(await creds.token(), 'b')

    async def test_errors(self) -> None:
        cases: list[tuple[httpx.Response, str]] = [
            (httpx.Response(503), 'token_http_503'),
            (httpx.Response(200, text='nope'), 'token_invalid'),
            (httpx.Response(200, json=[]), 'token_invalid'),
            (httpx.Response(200, json={'expires_in': 900}), 'token_invalid'),
            (httpx.Response(200, json={'access_token': 7}), 'token_invalid'),
            (
                httpx.Response(
                    200, json={'access_token': 'x', 'expires_in': 'soon'}
                ),
                'token_invalid',
            ),
        ]
        for response, code in cases:
            with self.subTest(code=code, body=response.content):
                self.responses = [response]
                async with self.client() as client:
                    creds = self.make(client)
                    with self.assertRaises(credentials.TokenError) as raised:
                        await creds.token()
                self.assertEqual(raised.exception.code, code)
                # Nothing is kept from a bad response.
                self.assertIsNone(creds._token)

    async def test_no_credential_makes_no_request(self) -> None:
        async with self.client() as client:
            with self.assertRaises(credentials.TokenError) as raised:
                await self.make(client, secret=None).token()
        error: typing.Any = raised.exception
        self.assertEqual(error.code, 'not_configured')
        self.assertIsNone(error.status_code)
        self.assertIn('IMBI_TEST_SA_CLIENT_ID', str(error))
        self.assertEqual(self.sent, [])
