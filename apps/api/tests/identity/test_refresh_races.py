"""Races between identity refreshes and revokes, against the live graph.

A refresh that loaded the connection before a revoke must not make it
active again (SEC-3). A refresh that loses to another refresh must not
mark a good connection expired (SEC-4).
"""

import asyncio
import contextlib
import typing
import unittest
import uuid
from unittest import mock

from imbi.api.identity import errors, flows, repository
from imbi.common import graph
from imbi.common.plugins.base import IdentityCredentials, IdentityProfile


class _GatedHandler:
    """An identity handler whose ``refresh`` waits for ``release``."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.revoked: list[str] = []
        self.refresh_result: IdentityCredentials | Exception = (
            IdentityCredentials(access_token='at-2', refresh_token='rt-2')
        )

    async def refresh(
        self, _ctx: object, _credentials: object, _refresh_token: str
    ) -> IdentityCredentials:
        self.entered.set()
        await self.release.wait()
        if isinstance(self.refresh_result, Exception):
            raise self.refresh_result
        return self.refresh_result

    async def revoke(
        self, _ctx: object, _credentials: object, token: str
    ) -> None:
        self.revoked.append(token)


class RefreshRaceTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        suffix = uuid.uuid4().hex[:8]
        self.user_id = f'user-{suffix}'
        self.integration_id = f'int-{suffix}'
        await self.graph.execute(
            'CREATE (:User {{id: {id}, email: {email}}})',
            {'id': self.user_id, 'email': f'{suffix}@example.com'},
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n) WHERE n.id = {id} OR n.user_id = {id} DETACH DELETE n',
            {'id': self.user_id},
        )
        await repository.upsert_connection(
            self.graph,
            self.integration_id,
            self.user_id,
            IdentityProfile(subject='sub-1'),
            IdentityCredentials(access_token='at-1', refresh_token='rt-1'),
            metadata={'login': 'octocat'},
        )

    def _handler(self, handler: _GatedHandler) -> typing.Any:
        return mock.patch.object(
            flows,
            '_load_identity_handler',
            new=mock.AsyncMock(
                return_value=({'options': {}}, mock.MagicMock(), handler, {})
            ),
        )

    async def _refresh(self) -> IdentityCredentials:
        return await flows.refresh_connection(
            self.graph,
            integration_id=self.integration_id,
            actor_user_id=self.user_id,
        )

    async def _start(
        self, handler: _GatedHandler
    ) -> asyncio.Task[IdentityCredentials]:
        """Start a refresh and wait, for a limited time, until it is
        in ``handler.refresh``.

        A refresh that fails before the gate raises its error here. A
        cleanup releases the gate and ends the task before the graph
        closes.
        """
        task = asyncio.create_task(self._refresh())

        async def cleanup() -> None:
            handler.release.set()
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

        self.addAsyncCleanup(cleanup)
        entered = asyncio.create_task(handler.entered.wait())
        done, _pending = await asyncio.wait(
            {task, entered}, timeout=10, return_when=asyncio.FIRST_COMPLETED
        )
        entered.cancel()
        if task in done and not handler.entered.is_set():
            task.result()
        if not done:
            self.fail('The refresh did not get to the identity handler')
        return task

    async def _connection(self) -> dict[str, typing.Any]:
        rows = await self.graph.execute(
            'MATCH (c:IdentityConnection {{integration_id: {i}, '
            'user_id: {u}}}) RETURN c AS c',
            {'i': self.integration_id, 'u': self.user_id},
            ['c'],
        )
        return typing.cast(
            'dict[str, typing.Any]', graph.parse_agtype(rows[0]['c'])
        )

    async def test_revoke_during_refresh_stays_revoked(self) -> None:
        handler = _GatedHandler()
        with self._handler(handler):
            refresh = await self._start(handler)
            await flows.revoke_connection(
                self.graph,
                integration_id=self.integration_id,
                actor_user_id=self.user_id,
            )
            handler.release.set()
            with self.assertRaises(errors.IdentityRefreshFailed):
                await refresh
        connection = await self._connection()
        self.assertEqual(connection['status'], 'revoked')
        self.assertIsNone(connection.get('access_token_encrypted'))
        self.assertIsNone(connection.get('refresh_token_encrypted'))
        # Both the old and the new tokens are revoked at the IdP,
        # refresh tokens included.
        self.assertEqual(handler.revoked, ['rt-1', 'at-1', 'rt-2', 'at-2'])

    async def test_refresh_keeps_metadata(self) -> None:
        handler = _GatedHandler()
        handler.release.set()
        with self._handler(handler):
            await self._refresh()
        connection = await self._connection()
        self.assertEqual(connection['status'], 'active')
        self.assertIn('octocat', str(connection.get('metadata')))
        loaded = await repository.load_connection(
            self.graph, self.integration_id, self.user_id
        )
        assert loaded is not None
        self.assertEqual(loaded.refresh_token, 'rt-2')

    async def test_losing_refresh_does_not_expire_connection(self) -> None:
        # Refresher 1 rotates rt-1 to rt-2. Refresher 2 loaded rt-1
        # too; the IdP refuses it once refresher 1 used it.
        winner = _GatedHandler()
        loser = _GatedHandler()
        loser.refresh_result = RuntimeError('invalid_grant')
        with self._handler(winner):
            first = await self._start(winner)
        with self._handler(loser):
            second = await self._start(loser)
        # Refresher 2 fails first, then refresher 1 writes.
        loser.release.set()
        with contextlib.suppress(errors.IdentityRefreshFailed):
            await second
        winner.release.set()
        await first
        connection = await self._connection()
        self.assertEqual(connection['status'], 'active')

    async def test_losing_refresh_after_winner_wrote(self) -> None:
        winner = _GatedHandler()
        loser = _GatedHandler()
        loser.refresh_result = RuntimeError('invalid_grant')
        with self._handler(winner):
            first = await self._start(winner)
        with self._handler(loser):
            second = await self._start(loser)
        winner.release.set()
        await first
        loser.release.set()
        # The winner stored good tokens, so the loser's caller gets them.
        result = await second
        self.assertEqual(result.access_token, 'at-2')
        connection = await self._connection()
        self.assertEqual(connection['status'], 'active')
