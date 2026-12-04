"""Tests for the shared stream-consumer steps."""

from __future__ import annotations

import os
import unittest
import uuid
from unittest import mock

from valkey import asyncio as valkey
from valkey import exceptions as valkey_exceptions

from imbi.api import streams


class EnsureGroupTests(unittest.IsolatedAsyncioTestCase):
    async def test_busygroup_is_ignored(self) -> None:
        client = mock.AsyncMock()
        client.xgroup_create = mock.AsyncMock(
            side_effect=Exception('BUSYGROUP Consumer Group already exists')
        )
        await streams.ensure_group(client, 's', 'g')  # should not raise

    async def test_other_error_is_logged(self) -> None:
        client = mock.AsyncMock()
        client.xgroup_create = mock.AsyncMock(
            side_effect=Exception('some other error')
        )
        with self.assertLogs('imbi.api.streams', level='WARNING'):
            await streams.ensure_group(client, 's', 'g')


class ClaimStaleTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_entries_from_xautoclaim(self) -> None:
        client = mock.AsyncMock()
        entries = [(b'1-0', {b'project_id': b'p1'})]
        client.xautoclaim = mock.AsyncMock(return_value=['0-0', entries, []])
        result = await streams.claim_stale(client, 's', 'g', 'w', 0)
        self.assertEqual(result, entries)

    async def test_returns_empty_on_exception(self) -> None:
        client = mock.AsyncMock()
        client.xautoclaim = mock.AsyncMock(side_effect=Exception('fail'))
        result = await streams.claim_stale(client, 's', 'g', 'w', 0)
        self.assertEqual(result, [])

    async def test_returns_empty_when_result_malformed(self) -> None:
        client = mock.AsyncMock()
        client.xautoclaim = mock.AsyncMock(return_value=None)
        result = await streams.claim_stale(client, 's', 'g', 'w', 0)
        self.assertEqual(result, [])

    async def test_returns_empty_when_msgs_not_list(self) -> None:
        client = mock.AsyncMock()
        # result[1] is not a list
        client.xautoclaim = mock.AsyncMock(return_value=['0-0', None, []])
        result = await streams.claim_stale(client, 's', 'g', 'w', 0)
        self.assertEqual(result, [])


class ReadNewTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_lost_group_is_created_again_from_zero(self) -> None:
        # SYN-1: every consumer, the scoring one included, recovers.
        client = mock.AsyncMock()
        client.xreadgroup = mock.AsyncMock(
            side_effect=valkey_exceptions.ResponseError('NOGROUP')
        )
        with mock.patch.object(streams.asyncio, 'sleep', mock.AsyncMock()):
            self.assertEqual([], await streams.read_new(client, 's', 'g', 'w'))
        self.assertEqual('0', client.xgroup_create.await_args.kwargs['id'])

    async def test_reads_one_entry_by_default(self) -> None:
        # SYN-6: an entry that waits in a batch has no renewal.
        client = mock.AsyncMock()
        client.xreadgroup = mock.AsyncMock(
            return_value=[[b's', [(b'1-0', {b'a': b'1'})]]]
        )
        entries = await streams.read_new(client, 's', 'g', 'w')
        self.assertEqual([(b'1-0', {b'a': b'1'})], entries)
        self.assertEqual(1, client.xreadgroup.await_args.kwargs['count'])
        self.assertEqual(2000, client.xreadgroup.await_args.kwargs['block'])

    async def test_does_not_wait_when_block_is_false(self) -> None:
        # After a stale entry, a read must not wait 2 seconds.
        client = mock.AsyncMock()
        client.xreadgroup = mock.AsyncMock(return_value=[])
        await streams.read_new(client, 's', 'g', 'w', block=False)
        self.assertIsNone(client.xreadgroup.await_args.kwargs['block'])


class LiveClaimStaleTests(unittest.IsolatedAsyncioTestCase):
    """XAUTOCLAIM against a real Valkey."""

    async def asyncSetUp(self) -> None:
        url = os.environ.get('VALKEY_URL')
        if not url:
            self.skipTest('VALKEY_URL is not set')
        self.client = valkey.Valkey.from_url(url)
        self.stream = f'test:{uuid.uuid4().hex}'

    async def asyncTearDown(self) -> None:
        await self.client.delete(self.stream)
        await self.client.aclose()

    async def test_finds_a_stale_entry_behind_many_live_entries(
        self,
    ) -> None:
        # With count=1 a call examines 10 pending entries.  A start at
        # 0-0 for each call does not get past 12 live entries.
        await streams.ensure_group(self.client, self.stream, 'g')
        for n in range(13):
            await self.client.xadd(self.stream, {'n': str(n)})
        read = await self.client.xreadgroup(
            'g', 'a', {self.stream: '>'}, count=13
        )
        ids = [msg_id for msg_id, _fields in read[0][1]]
        # Age only the last entry.  The first 12 stay live, as running
        # jobs do: their idle time is far below the 60-second limit, so
        # the test does not depend on timing.
        await self.client.xclaim(
            self.stream,
            'g',
            'a',
            min_idle_time=0,
            message_ids=[ids[12]],
            idle=120_000,
            justid=True,
        )
        claimed: list[bytes] = []
        for _ in range(3):
            claimed += [
                msg_id
                for msg_id, _fields in await streams.claim_stale(
                    self.client, self.stream, 'g', 'b', 60_000
                )
            ]
        self.assertEqual([ids[12]], claimed)
