import json
import unittest

import httpx

from imbi.common.llm import proxy


class DecideTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_to_imbi_api(self) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={'answers': {'q': {}}})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients = proxy.ProxyClients('http://api/', 'ik_svc', http_client=http)
        result = await clients.decide(
            'ada@example.com', 'acme', 'jev', {'s': 1}, {'q': {}}
        )
        await clients.aclose()
        self.assertEqual(result, {'answers': {'q': {}}})
        (request,) = sent
        self.assertEqual(str(request.url), 'http://api/ai/v1/decide')
        self.assertEqual(request.headers['authorization'], 'Bearer ik_svc')
        self.assertEqual(request.headers['x-imbi-user'], 'ada@example.com')
        self.assertEqual(request.headers['x-imbi-org'], 'acme')
        self.assertEqual(
            json.loads(request.content),
            {'model': 'jev', 'state': {'s': 1}, 'questions': {'q': {}}},
        )

    async def test_an_error_raises(self) -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(422))
        )
        clients = proxy.ProxyClients('http://api', 'ik_svc', http_client=http)
        with self.assertRaises(httpx.HTTPStatusError):
            await clients.decide('a@b.c', 'acme', 'jev', 's', {'q': {}})
        await clients.aclose()
