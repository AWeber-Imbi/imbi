"""Tests for the service pauses (ADR 0034).

These run against the live Postgres that ``root:services`` boots. Each
test pauses a service name of its own, so that the engines of other
tests run on.
"""

import typing
import unittest
import uuid
from unittest import mock

import dotenv
import psycopg

from imbi.common import pauses, settings

dotenv.load_dotenv()


class PausesTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await pauses.initialize()
        self.conn = await psycopg.AsyncConnection.connect(
            str(settings.Postgres().url), autocommit=True
        )
        self.addAsyncCleanup(self.conn.close)
        self.service = f'test-{uuid.uuid4().hex[:8]}'
        self.addAsyncCleanup(pauses.resume, self.conn, self.service)

    async def _row(self) -> dict[str, typing.Any]:
        rows = await pauses.pauses(self.conn)
        return next(row for row in rows if row['service'] == self.service)

    async def test_a_service_without_a_row_is_not_paused(self) -> None:
        self.assertFalse(await pauses.paused(self.conn, self.service))

    async def test_pause_and_resume(self) -> None:
        await pauses.pause(self.conn, self.service, 'ops', 'deploy')
        self.assertTrue(await pauses.paused(self.conn, self.service))
        row = await self._row()
        self.assertEqual((row['paused_by'], row['reason']), ('ops', 'deploy'))
        self.assertTrue(await pauses.resume(self.conn, self.service))
        self.assertFalse(await pauses.paused(self.conn, self.service))
        self.assertFalse(await pauses.resume(self.conn, self.service))

    async def test_a_second_pause_changes_only_the_reason(self) -> None:
        await pauses.pause(self.conn, self.service, 'ops', 'deploy')
        first = await self._row()
        await pauses.pause(self.conn, self.service, 'dev', 'db')
        second = await self._row()
        self.assertEqual(
            (second['paused_at'], second['paused_by'], second['reason']),
            (first['paused_at'], 'ops', 'db'),
        )

    async def test_resume_wakes_the_loop_of_the_service(self) -> None:
        channel = f'test_{uuid.uuid4().hex[:8]}'
        listener = await psycopg.AsyncConnection.connect(
            str(settings.Postgres().url), autocommit=True
        )
        self.addAsyncCleanup(listener.close)
        await listener.execute(f'LISTEN {channel}')
        await pauses.pause(self.conn, self.service, 'ops', None)
        with mock.patch.dict(
            pauses._WAKE_CHANNELS,  # pyright: ignore[reportPrivateUsage]
            {self.service: channel},
        ):
            self.assertTrue(await pauses.resume(self.conn, self.service))
        notes = listener.notifies(timeout=5, stop_after=1)
        self.assertEqual([note.channel async for note in notes], [channel])
