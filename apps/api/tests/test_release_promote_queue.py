"""Tests for the release-promote watch queue."""

from __future__ import annotations

import unittest
from unittest import mock

from valkey import exceptions as valkey_exceptions

from imbi.api.release_promote import queue


class GroupRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_survives_a_failed_start_and_recreates_a_lost_group(
        self,
    ) -> None:
        # SYN-1: Valkey is down at start, then the group is missing.
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(return_value=None)
        client.xautoclaim = mock.AsyncMock(return_value=[b'0-0', []])
        client.xgroup_create = mock.AsyncMock(
            side_effect=[ConnectionError('down'), None]
        )
        client.xreadgroup = mock.AsyncMock(
            side_effect=[valkey_exceptions.ResponseError('NOGROUP'), []]
        )
        stop = mock.Mock()
        stop.is_set = mock.Mock(side_effect=[False, False, True])
        with mock.patch.object(queue.asyncio, 'sleep', mock.AsyncMock()):
            await queue.consume_release_promote(
                client, mock.AsyncMock(), consumer='w', stop=stop
            )
        self.assertEqual(2, client.xgroup_create.await_count)
        self.assertEqual('0', client.xgroup_create.await_args.kwargs['id'])

    async def test_a_failed_dead_letter_does_not_end_the_consumer(
        self,
    ) -> None:
        # SYN-1: a Valkey error in stale handling must not end the loop.
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(return_value=None)
        client.xautoclaim = mock.AsyncMock(
            return_value=[b'0-0', [(b'1-0', {b'job': b'{}'})]]
        )
        client.xpending_range = mock.AsyncMock(
            return_value=[{'times_delivered': queue.MAX_DELIVERIES}]
        )
        client.xadd = mock.AsyncMock(side_effect=ConnectionError('down'))
        client.xreadgroup = mock.AsyncMock(return_value=[])
        stop = mock.Mock()
        stop.is_set = mock.Mock(side_effect=[False, False, True])
        with mock.patch.object(queue.asyncio, 'sleep', mock.AsyncMock()):
            await queue.consume_release_promote(
                client, mock.AsyncMock(), consumer='w', stop=stop
            )
        self.assertEqual(2, client.xadd.await_count)
