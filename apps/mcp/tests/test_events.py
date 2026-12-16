import typing
import unittest
from unittest import mock

import fastmcp
import fastmcp_events
import httpx2
from mcp.shared.exceptions import MCPError

from imbi.mcp import events, server

type Body = dict[str, typing.Any]

TICKET_ROW: Body = {
    'event_id': '5f0c1f7e-7d0e-4a55-9a43-6c1f6f3f8a01',
    'short_id': 'T-1',
    'type': 'state.changed',
    'actor_kind': 'human',
    'actor_id': 'alice@example.com',
    'at': '2026-12-16T12:00:00.123456Z',
    'status': 'closed',
}

OPERATION_ROW: Body = {
    'id': 'entry-1',
    'revision': 1_797_000_000_000_000,
    'entry_type': 'Deployed',
    'project_id': 'p1',
    'project_slug': 'web',
    'environment_slug': 'production',
    'version': '1.2.3',
    'status': 'success',
    'completed_at': '2026-12-16T12:00:00Z',
}


def _client(target: fastmcp.FastMCP) -> fastmcp.Client[typing.Any]:
    return fastmcp.Client(
        target, extensions=[fastmcp_events.EventsClientExtension()]
    )


class EventsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.status = 200
        self.rows: list[Body] = []
        self.requests: list[httpx2.Request] = []
        client = httpx2.AsyncClient(
            base_url='http://api', transport=httpx2.MockTransport(self._api)
        )
        self.server = fastmcp.FastMCP('test')
        self.server.add_extension(events.extension(client, '/api'))

    def _api(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        after = request.url.params.get('after')
        return httpx2.Response(
            self.status,
            json={
                'data': self.rows if after else [],
                'cursor': 'c2' if after else 'c1',
                'has_more': False,
                'truncated': False,
            },
        )

    async def _poll(
        self, name: str, arguments: Body, **options: typing.Any
    ) -> fastmcp_events.PollEventsResult:
        async with _client(self.server) as client:
            return await fastmcp_events.poll_events_mcp(
                client, name, arguments, **options
            )

    async def test_lists_the_event_types(self) -> None:
        async with _client(self.server) as client:
            listed = await fastmcp_events.list_events(client)
        self.assertEqual(
            {'ticket.changed', 'operation.logged'}, {e.name for e in listed}
        )
        for event in listed:
            self.assertEqual({'poll', 'push'}, set(event.delivery))

    async def test_first_poll_gives_a_position(self) -> None:
        result = await self._poll('ticket.changed', {'organization': 'acme'})
        self.assertEqual([], list(result.events))
        self.assertEqual('c1', result.cursor)
        self.assertNotIn('after', self.requests[0].url.params)

    async def test_ticket_event(self) -> None:
        self.rows = [TICKET_ROW]
        result = await self._poll(
            'ticket.changed',
            {
                'organization': 'acme',
                'ticket': 'T-1',
                'types': ['state.changed', 'ticket.created'],
            },
            cursor='c1',
        )
        [event] = result.events
        self.assertEqual(TICKET_ROW['event_id'], event.event_id)
        self.assertEqual(
            {
                'ticket': 'T-1',
                'type': 'state.changed',
                'status': 'closed',
                'actor_kind': 'human',
                'actor_id': 'alice@example.com',
            },
            event.data,
        )
        self.assertEqual('c2', result.cursor)
        url = self.requests[0].url
        self.assertEqual('/api/organizations/acme/tickets/feed', url.path)
        self.assertEqual('T-1', url.params['ticket'])
        self.assertEqual(
            ['state.changed', 'ticket.created'], url.params.get_list('type')
        )

    async def test_operation_event(self) -> None:
        self.rows = [OPERATION_ROW]
        result = await self._poll(
            'operation.logged',
            {
                'organization': 'acme',
                'project': 'web',
                'environment': 'production',
                'entry_type': 'Deployed',
            },
            cursor='c1',
        )
        [event] = result.events
        self.assertEqual('entry-1:1797000000000000', event.event_id)
        self.assertEqual('success', event.data['status'])
        params = self.requests[0].url.params
        self.assertEqual('web', params['project_slug'])
        self.assertEqual('production', params['environment_slug'])
        self.assertEqual('Deployed', params['entry_type'])

    async def test_organization_must_be_a_slug(self) -> None:
        for organization in ('..', 'a/b', 'a?x=', ''):
            with (
                self.subTest(organization=organization),
                self.assertRaises(MCPError) as raised,
            ):
                await self._poll(
                    'ticket.changed', {'organization': organization}
                )
            self.assertEqual(-32602, raised.exception.error.code)
        self.assertEqual([], self.requests)

    async def test_age_limit_is_sent_as_since(self) -> None:
        await self._poll(
            'ticket.changed',
            {'organization': 'acme'},
            cursor='c1',
            max_age_ms=60_000,
        )
        self.assertIn('since', self.requests[0].url.params)

    async def test_api_refusal_is_the_answer(self) -> None:
        for status, code in (
            (400, -32602),
            (401, -32024),
            (403, -32024),
            (404, -32023),
        ):
            with self.subTest(status=status):
                self.status = status
                with self.assertRaises(MCPError) as raised:
                    await self._poll('ticket.changed', {'organization': 'x'})
                self.assertEqual(code, raised.exception.error.code)

    async def test_lost_access_ends_a_stream(self) -> None:
        with mock.patch.object(events, 'POLL_INTERVAL_MS', 10):
            self.setUp()
        self.rows = [TICKET_ROW]
        received: list[str] = []
        async with _client(self.server) as client:
            subscription = fastmcp_events.subscribe_events(
                client,
                'ticket.changed',
                {'organization': 'acme'},
                delivery='push',
            )
            with self.assertRaises(MCPError) as raised:
                async for event in subscription:
                    received.append(event.event_id)
                    self.status = 401
        self.assertEqual(-32024, raised.exception.error.code)
        self.assertEqual([TICKET_ROW['event_id']], received)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def _event_types(self, **options: typing.Any) -> list[str]:
        spec = {
            'openapi': '3.1.0',
            'info': {'title': 'Imbi', 'version': '1'},
            'paths': {
                '/users/me': {
                    'get': {
                        'operationId': 'profile',
                        'responses': {'200': {'description': 'OK'}},
                    }
                }
            },
        }
        response = httpx2.Response(
            200, json=spec, request=httpx2.Request('GET', 'http://api')
        )
        with mock.patch('imbi.mcp.server.httpx2.get', return_value=response):
            built = server.create_server('http://api', **options)
        async with _client(built) as client:
            return [e.name for e in await fastmcp_events.list_events(client)]

    async def test_events_are_off_by_default(self) -> None:
        with self.assertRaisesRegex(RuntimeError, 'does not advertise'):
            await self._event_types()

    async def test_events_can_be_turned_on(self) -> None:
        self.assertIn(
            'ticket.changed', await self._event_types(serve_events=True)
        )
