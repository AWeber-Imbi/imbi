"""Tests for the shared stream-consumer steps."""

from __future__ import annotations

import unittest
from unittest import mock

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
