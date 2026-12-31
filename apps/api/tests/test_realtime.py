"""Tests for the ``/realtime`` WebSocket (ADR 0023), against the live
Valkey that ``root:services`` boots."""

import asyncio
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import jwt
from fastapi import testclient
from starlette import websockets

from imbi.api import realtime
from imbi.api.auth import permissions
from imbi.api.endpoints import initiatives
from imbi.common import graph, lifespan, valkey
from imbi.common import realtime as events

ORIGIN = {'origin': 'http://localhost:8000'}


def _read_until(socket: typing.Any, type_: str) -> dict[str, typing.Any]:
    while (message := socket.receive_json())['type'] != type_:
        pass
    return message


class RealtimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.topic = f'initiative:acme:{uuid.uuid4().hex}'
        self.auth = mock.Mock(
            is_admin=False,
            permissions={'initiative:read'},
            principal_name='a@example.com',
        )
        # ``Hub.allowed`` checks a copy.
        self.auth.model_copy.return_value = self.auth
        self.authenticate = mock.AsyncMock(
            return_value=(mock.Mock(), self.auth)
        )
        self.member = mock.AsyncMock()
        for patch in (
            mock.patch.object(realtime, 'PRESENCE_REFRESH', 0.1),
            mock.patch.object(realtime.Hub, 'authenticate', self.authenticate),
            mock.patch.object(
                realtime.organizations, 'check_member', self.member
            ),
            mock.patch.object(
                realtime, '_expires', return_value=4_000_000_000.0
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

        hooks = lifespan.Lifespan(
            valkey.valkey_lifespan, realtime.hub_lifespan
        )
        hooks[graph.graph_lifespan] = mock.Mock()
        app = fastapi.FastAPI(lifespan=hooks)
        app.router.add_websocket_route('/realtime', realtime.endpoint)

        @app.post('/publish')
        async def publish(resource: str) -> None:
            await events.publish(
                self.topic,
                events.Invalidate(
                    topic=self.topic, resource=resource, actor='b'
                ),
            )

        @app.post('/permissions')
        async def permissions_changed() -> None:
            await events.publish_permissions()

        self.client = testclient.TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        # The subscriber connects in the background.
        for _ in range(50):
            try:
                with self.connect() as socket:
                    socket.send_json({'type': 'x', 'topic': self.topic})
                    socket.receive_json()
                return
            except websockets.WebSocketDisconnect:
                pass
        self.fail('The hub did not start')

    def connect(self, **headers: str) -> typing.Any:
        return self.client.websocket_connect(
            '/realtime', headers=ORIGIN | headers
        )

    def subscribe(self, socket: typing.Any) -> None:
        socket.send_json({'type': 'subscribe', 'topic': self.topic})
        _read_until(socket, 'subscribed')

    def test_events_reach_each_subscriber(self) -> None:
        with self.connect() as first, self.connect() as second:
            self.subscribe(first)
            self.subscribe(second)
            self.client.post('/publish', params={'resource': 'messages'})
            for socket in (first, second):
                event = _read_until(socket, 'invalidate')
                self.assertEqual(event['resource'], 'messages')
                self.assertEqual(event['topic'], self.topic)

    def test_refused_without_the_permission(self) -> None:
        self.auth.permissions = set()
        with self.connect() as socket:
            socket.send_json({'type': 'subscribe', 'topic': self.topic})
            self.assertEqual(_read_until(socket, 'error')['code'], 'forbidden')

    def test_refused_outside_the_organization(self) -> None:
        self.member.side_effect = fastapi.HTTPException(status_code=403)
        with self.connect() as socket:
            socket.send_json({'type': 'subscribe', 'topic': self.topic})
            self.assertEqual(_read_until(socket, 'error')['code'], 'forbidden')

    def test_bad_messages_keep_the_socket_open(self) -> None:
        with self.connect() as socket:
            for text in ('x', '{}', '{"type":"subscribe","topic":"nope:a"}'):
                socket.send_text(text)
                self.assertEqual(
                    _read_until(socket, 'error')['code'], 'bad_message'
                )
            self.subscribe(socket)

    def test_presence(self) -> None:
        with self.connect() as first:
            self.subscribe(first)
            first.send_json(
                {
                    'type': 'presence',
                    'topic': self.topic,
                    'state': {'typing': True},
                }
            )
            message = _read_until(first, 'presence')
            while not message['members']:
                message = _read_until(first, 'presence')
            [member] = message['members']
            self.assertEqual(member['user'], 'a@example.com')
            self.assertEqual(member['state'], {'typing': True})
            # A new subscriber gets who is here.
            with self.connect() as second:
                self.subscribe(second)
                snapshot = _read_until(second, 'presence')
                self.assertEqual(len(snapshot['members']), 1)
            first.send_json(
                {'type': 'presence', 'topic': self.topic, 'state': None}
            )
            message = _read_until(first, 'presence')
            while message['members']:
                message = _read_until(first, 'presence')

    def test_presence_state_is_validated(self) -> None:
        with self.connect() as socket:
            self.subscribe(socket)
            socket.send_json(
                {
                    'type': 'presence',
                    'topic': self.topic,
                    'state': {'typing': True, 'draft': 'secret'},
                }
            )
            self.assertEqual(
                _read_until(socket, 'error')['code'], 'bad_message'
            )

    def test_a_lost_permission_ends_the_subscription(self) -> None:
        with self.connect() as socket:
            self.subscribe(socket)
            self.auth.permissions = set()
            self.client.post('/permissions')
            self.assertEqual(_read_until(socket, 'error')['code'], 'forbidden')

    def _assert_closed(self, socket: typing.Any, code: int) -> None:
        with self.assertRaises(websockets.WebSocketDisconnect) as raised:
            _read_until(socket, 'never')
        self.assertEqual(raised.exception.code, code)

    def test_a_socket_is_checked_again_without_an_event(self) -> None:
        with (
            mock.patch.object(realtime, 'REAUTHORIZE_SECONDS', 0),
            self.connect() as socket,
        ):
            _read_until(socket, 'ping')
            # No ``permissions`` event: the event is lost.
            self.authenticate.side_effect = fastapi.HTTPException(401)
            self._assert_closed(socket, realtime.UNAUTHORIZED)

    def test_a_failed_reauthorization_closes_the_socket(self) -> None:
        for broken in (self.authenticate, self.member):
            with self.connect() as socket:
                self.subscribe(socket)
                broken.side_effect = RuntimeError('database is down')
                self.client.post('/permissions')
                self._assert_closed(socket, realtime.TRY_AGAIN_LATER)
            broken.side_effect = None

    def test_a_socket_with_no_topics_is_checked_again(self) -> None:
        with self.connect() as socket:
            _read_until(socket, 'ping')
            self.authenticate.side_effect = fastapi.HTTPException(401)
            self.client.post('/permissions')
            self._assert_closed(socket, realtime.UNAUTHORIZED)

    def test_a_change_during_the_handshake_is_not_lost(self) -> None:
        calls = 0

        async def authenticate(_socket: object) -> tuple[object, object]:
            nonlocal calls
            calls += 1
            if calls > 1:
                raise fastapi.HTTPException(401)
            await events.publish_permissions()
            await asyncio.sleep(0.5)  # The event arrives during the read.
            return mock.Mock(), self.auth

        self.authenticate.side_effect = authenticate
        with self.connect() as socket:
            self._assert_closed(socket, realtime.UNAUTHORIZED)

    def test_bad_token_and_origin(self) -> None:
        # Refused before the handshake is accepted.
        with self.assertRaises(websockets.WebSocketDisconnect) as raised:
            with self.connect(origin='https://evil.example'):
                pass
        self.assertEqual(raised.exception.code, realtime.POLICY_VIOLATION)
        self.authenticate.side_effect = jwt.InvalidTokenError
        with self.connect() as socket:
            with self.assertRaises(websockets.WebSocketDisconnect) as raised:
                socket.receive_json()
        self.assertEqual(raised.exception.code, realtime.UNAUTHORIZED)


class AllowedTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_organization_does_not_narrow_the_next(self) -> None:
        async def narrow(
            org_slug: str, db: object, auth: permissions.AuthContext
        ) -> None:
            if org_slug == 'other':
                auth.permissions = set()

        auth = permissions.AuthContext(
            auth_method='jwt', permissions={'initiative:read'}
        )
        hub = realtime.Hub()
        with mock.patch.object(realtime.organizations, 'check_member', narrow):
            found = [
                await hub.allowed(mock.Mock(), auth, f'initiative:{org}:A')
                for org in ('other', 'acme')
            ]
        self.assertEqual(found, [False, True])


#: The mutating routes of the PM agent of an initiative. None: it
#: publishes, and ``RealtimeEventTests`` shows it. Else: why not.
PUBLISHES = {
    'claim_pm_work': None,
    'fail_pm_work': None,
    'finish_pm_work': None,
    'run_pm_agent': None,
    'post_initiative_message': None,
    'accept_initiative_proposal': None,
    'reject_initiative_proposal': None,
    'set_pm_agent': 'A setting of the organization, on no initiative page',
}


class ContractTests(unittest.TestCase):
    def test_each_pm_write_route_is_listed(self) -> None:
        found = set()
        for router in (
            initiatives.initiatives_router,
            initiatives.pm_agent_router,
        ):
            for route in router.routes:
                if not isinstance(route, fastapi.routing.APIRoute):
                    self.fail(f'{route!r} is not an API route')
                if route.methods <= {'GET', 'HEAD'}:
                    continue
                if router is initiatives.pm_agent_router or (
                    any(
                        part in route.path
                        for part in ('pm-agent', 'proposals', 'messages')
                    )
                ):
                    found.add(route.endpoint.__name__)
        self.assertEqual(found, set(PUBLISHES))
