"""Tests for the UDS broker transport and the dry-run sentinel."""

import asyncio
import copy
import json
import pathlib
import tempfile
import unittest

from imbi.swarm import broker, clients, errors, hooks, models
from libraries.swarm.tests import base


class UnixSocketBrokerTestCase(unittest.IsolatedAsyncioTestCase):
    """A minimal HTTP/1.1 server at a unix socket stands in for the runner."""

    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / 'broker.sock'
        self.requests: list[tuple[str, str, bytes]] = []
        self.status = '200 OK'
        self.headers: dict[str, str] = {}
        self.server = await asyncio.start_unix_server(
            self._handle, path=str(self.path)
        )
        self.addAsyncCleanup(self._close)

    async def _close(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b'\r\n\r\n')
        lines = head.decode().split('\r\n')
        method, target, _ = lines[0].split(' ')
        headers = dict(
            line.lower().split(': ', 1) for line in lines[1:] if line
        )
        body = await reader.readexactly(int(headers.get('content-length', 0)))
        self.requests.append((method, target, body))
        payload = b'{"ok": true}'
        extra = ''.join(f'{k}: {v}\r\n' for k, v in self.headers.items())
        writer.write(
            f'HTTP/1.1 {self.status}\r\n'
            'Content-Type: application/json\r\n'
            f'Content-Length: {len(payload)}\r\n{extra}\r\n'.encode()
            + payload
        )
        await writer.drain()
        writer.close()

    async def test_push(self) -> None:
        unix = broker.UnixSocketBroker(self.path)
        await unix.push(pathlib.Path('/workspace/repository'), 'main', 'abc')
        method, target, body = self.requests[0]
        self.assertEqual((method, target), ('POST', '/git/push'))
        self.assertEqual(
            json.loads(body),
            {
                'repository': '/workspace/repository',
                'branch': 'main',
                'commit': 'abc',
            },
        )

    async def test_delete_branch(self) -> None:
        await broker.UnixSocketBroker(self.path).delete_branch('feature')
        method, target, body = self.requests[0]
        self.assertEqual((method, target), ('POST', '/git/delete-branch'))
        self.assertEqual(json.loads(body), {'branch': 'feature'})

    async def test_run_session(self) -> None:
        reply = await broker.UnixSocketBroker(self.path).run_session(
            {'prompt': 'p'}
        )
        self.assertEqual(reply, {'ok': True})
        self.assertEqual(
            self.requests, [('POST', '/swarm/session', b'{"prompt":"p"}')]
        )

    async def test_conflict(self) -> None:
        self.status = '409 Conflict'
        with self.assertRaises(errors.BranchConflict):
            await broker.UnixSocketBroker(self.path).delete_branch('main')

    async def test_client_requests_go_over_the_socket(self) -> None:
        config = base.configuration(broker=broker.UnixSocketBroker(self.path))
        try:
            imbi = clients.Imbi.get_instance(config=config)
            result = await imbi.request_json('GET', '/projects')
        finally:
            await clients.HTTPClient.aclose()
        self.assertEqual(result, {'ok': True})
        method, target, _ = self.requests[0]
        self.assertEqual(
            (method, target), ('GET', '/imbi/api/organizations/test/projects')
        )

    async def test_would_write_is_reported(self) -> None:
        self.status = '202 Accepted'
        self.headers = {broker.WOULD_WRITE_HEADER: 'true'}
        events: list[models.ProjectEvent] = []

        async def reporter(event: models.ProjectEvent) -> None:
            events.append(event)

        config = base.configuration(broker=broker.UnixSocketBroker(self.path))
        token = hooks.session.set(hooks.Session(reporter))
        try:
            imbi = clients.Imbi.get_instance(config=config)
            result = await imbi.request_json('POST', '/things', json={})
        finally:
            hooks.session.reset(token)
            await clients.HTTPClient.aclose()
        self.assertIsInstance(result, broker.DryRunValue)
        self.assertEqual(
            [event.kind for event in events],
            [models.ProjectEventKind.external_write],
        )

    async def test_git_operations_are_reported(self) -> None:
        events: list[models.ProjectEvent] = []

        async def reporter(event: models.ProjectEvent) -> None:
            events.append(event)

        token = hooks.session.set(hooks.Session(reporter))
        try:
            unix = broker.UnixSocketBroker(self.path)
            await unix.push(pathlib.Path('/w/repository'), 'main', 'abc')
            await unix.delete_branch('feature')
        finally:
            hooks.session.reset(token)
        self.assertEqual(
            [(e.kind, e.data['url']) for e in events],
            [
                (
                    models.ProjectEventKind.external_write,
                    'http://broker/git/push',
                ),
                (
                    models.ProjectEventKind.external_write,
                    'http://broker/git/delete-branch',
                ),
            ],
        )


class DryRunValueTestCase(unittest.TestCase):
    def test_each_use_skips(self) -> None:
        value = broker.DryRunValue('POST /things')
        for use in (
            str,
            bool,
            len,
            iter,
            lambda v: v['key'],
            lambda v: 'key' in v,
            lambda v: v == 1,
            lambda v: v.id,
        ):
            with (
                self.subTest(use=use),
                self.assertRaises(errors.SkippedInDryRun),
            ):
                use(value)

    def test_safe_operations(self) -> None:
        value = broker.DryRunValue('POST /things')
        self.assertIn('POST /things', repr(value))
        self.assertIsInstance(hash(value), int)
        self.assertIsInstance(copy.deepcopy(value), broker.DryRunValue)
        self.assertFalse(hasattr(value, '__missing_dunder__'))
