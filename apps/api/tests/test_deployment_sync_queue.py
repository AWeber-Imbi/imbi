"""Tests for the deployment-resync queue."""

from __future__ import annotations

import asyncio
import os
import time
import unittest
import uuid
from unittest import mock

from valkey import asyncio as valkey
from valkey import exceptions as valkey_exceptions

from imbi.api import streams
from imbi.api.deployment_sync import queue
from imbi.api.deployment_sync.service import DeploymentSyncUnavailable
from imbi.common.plugins.errors import (
    PluginInstallationMissing,
    PluginRateLimited,
)


def _summary(**kwargs: int) -> mock.Mock:
    summary = mock.Mock()
    summary.observed = kwargs.get('observed', 0)
    summary.releases_created = kwargs.get('releases_created', 0)
    summary.releases_updated = kwargs.get('releases_updated', 0)
    summary.events_recorded = kwargs.get('events_recorded', 0)
    summary.errors = []
    return summary


class EnqueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_xadds_when_debounce_acquired(self) -> None:
        client = mock.AsyncMock()
        client.set = mock.AsyncMock(return_value=True)
        client.xadd = mock.AsyncMock()
        result = await queue.enqueue_deployment_sync(
            client, 'octo', 'p1', 'alice', limit=50
        )
        self.assertTrue(result)
        client.xadd.assert_awaited_once()
        args, _ = client.xadd.await_args
        self.assertEqual(args[0], queue.STREAM)
        self.assertEqual(args[1]['project_id'], 'p1')
        self.assertEqual(args[1]['org_slug'], 'octo')
        self.assertEqual(args[1]['requested_by'], 'alice')
        self.assertEqual(args[1]['limit'], '50')

    async def test_enqueue_skips_when_debounced(self) -> None:
        client = mock.AsyncMock()
        client.set = mock.AsyncMock(return_value=None)
        client.xadd = mock.AsyncMock()
        result = await queue.enqueue_deployment_sync(client, 'octo', 'p1')
        self.assertFalse(result)
        client.xadd.assert_not_called()

    async def test_enqueue_none_client_returns_false(self) -> None:
        self.assertFalse(
            await queue.enqueue_deployment_sync(None, 'octo', 'p1')
        )


class ParseLimitTests(unittest.TestCase):
    def test_parses_and_clamps(self) -> None:
        self.assertEqual(1, queue._parse_limit(None))
        self.assertEqual(1, queue._parse_limit(''))
        self.assertEqual(1, queue._parse_limit('bogus'))
        self.assertEqual(50, queue._parse_limit('50'))
        self.assertEqual(1, queue._parse_limit('0'))
        self.assertEqual(queue.MAX_LIMIT, queue._parse_limit('500'))


class ProcessMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_sets_running_then_success(self) -> None:
        db = mock.AsyncMock()
        summary = _summary(observed=3, events_recorded=2)
        with (
            mock.patch.object(
                queue, 'run_resync', mock.AsyncMock(return_value=summary)
            ) as run,
            mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss,
        ):
            await queue._process_message(
                db,
                {
                    'project_id': 'p1',
                    'org_slug': 'octo',
                    'requested_by': 'a',
                    'limit': '25',
                },
            )
        run.assert_awaited_once_with(db, 'octo', 'p1', 25)
        statuses = [c.kwargs['status'] for c in ss.await_args_list]
        self.assertEqual(['running', 'success'], statuses)
        success = ss.await_args_list[-1].kwargs
        self.assertIs(summary, success['summary'])

    async def test_unavailable_marks_failed_without_raising(self) -> None:
        db = mock.AsyncMock()
        with (
            mock.patch.object(
                queue,
                'run_resync',
                mock.AsyncMock(side_effect=DeploymentSyncUnavailable('nope')),
            ),
            mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss,
        ):
            await queue._process_message(db, {'project_id': 'p1'})
        self.assertEqual('failed', ss.await_args_list[-1].kwargs['status'])

    async def test_app_not_installed_marks_failed_with_a_warning(
        self,
    ) -> None:
        db = mock.AsyncMock()
        with (
            mock.patch.object(
                queue,
                'run_resync',
                mock.AsyncMock(
                    side_effect=PluginInstallationMissing('not installed')
                ),
            ),
            mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss,
            self.assertLogs(queue.LOGGER, 'WARNING') as logs,
        ):
            await queue._process_message(db, {'project_id': 'p1'})
        self.assertEqual('failed', ss.await_args_list[-1].kwargs['status'])
        self.assertEqual(['WARNING'], [r.levelname for r in logs.records])

    async def test_other_error_marks_failed_and_raises(self) -> None:
        db = mock.AsyncMock()
        with (
            mock.patch.object(
                queue,
                'run_resync',
                mock.AsyncMock(side_effect=RuntimeError('boom')),
            ),
            mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss,
        ):
            with self.assertRaises(RuntimeError):
                await queue._process_message(db, {'project_id': 'p1'})
        self.assertEqual('failed', ss.await_args_list[-1].kwargs['status'])

    async def test_missing_project_id_is_noop(self) -> None:
        db = mock.AsyncMock()
        with mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss:
            await queue._process_message(db, {})
        ss.assert_not_awaited()

    async def test_rate_limited_marks_queued_and_raises(self) -> None:
        db = mock.AsyncMock()
        with (
            mock.patch.object(
                queue,
                'run_resync',
                mock.AsyncMock(
                    side_effect=PluginRateLimited(retry_at=time.time() + 600)
                ),
            ),
            mock.patch.object(queue, 'set_status', mock.AsyncMock()) as ss,
        ):
            with self.assertRaises(PluginRateLimited):
                await queue._process_message(db, {'project_id': 'p1'})
        statuses = [c.kwargs['status'] for c in ss.await_args_list]
        # running -> queued (NOT failed); re-raised for the pause handler.
        self.assertEqual(['running', 'queued'], statuses)


class ConsumerTests(unittest.IsolatedAsyncioTestCase):
    async def test_xack_on_success(self) -> None:
        client = mock.AsyncMock()
        with mock.patch.object(queue, '_process_message', mock.AsyncMock()):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1'})],
                mock.AsyncMock(),
                'w',
            )
        client.xack.assert_awaited_once()

    async def test_no_xack_on_exception(self) -> None:
        client = mock.AsyncMock()
        with mock.patch.object(
            queue,
            '_process_message',
            mock.AsyncMock(side_effect=RuntimeError('boom')),
        ):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1'})],
                mock.AsyncMock(),
                'w',
            )
        client.xack.assert_not_called()

    async def test_renews_claim_while_processing(self) -> None:
        # A long-running backfill must keep XCLAIMing its own message
        # (JUSTID -> no delivery-count bump) so another worker's
        # stale-reclaim never duplicate-processes an in-flight job.
        client = mock.AsyncMock()

        async def _slow(db: object, fields: dict[str, str]) -> None:
            del db, fields
            await asyncio.sleep(0.05)

        with (
            mock.patch.object(queue, 'CLAIM_RENEW_SECONDS', 0.01),
            mock.patch.object(queue, '_process_message', _slow),
        ):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1'})],
                mock.AsyncMock(),
                'w',
            )
        client.xclaim.assert_awaited()
        kwargs = client.xclaim.await_args.kwargs
        self.assertEqual(0, kwargs['min_idle_time'])
        self.assertEqual([b'1-0'], kwargs['message_ids'])
        self.assertTrue(kwargs['justid'])
        client.xack.assert_awaited_once()

    async def test_renewal_stops_after_processing(self) -> None:
        client = mock.AsyncMock()
        with (
            mock.patch.object(queue, 'CLAIM_RENEW_SECONDS', 0.01),
            mock.patch.object(queue, '_process_message', mock.AsyncMock()),
        ):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1'})],
                mock.AsyncMock(),
                'w',
            )
            renews = client.xclaim.await_count
            await asyncio.sleep(0.05)
        # The renewer was cancelled with the job; no further XCLAIMs.
        self.assertEqual(renews, client.xclaim.await_count)

    async def test_dlq_after_max_deliveries(self) -> None:
        client = mock.AsyncMock()
        client.xpending_range = mock.AsyncMock(
            return_value=[{'times_delivered': queue.MAX_DELIVERIES}]
        )
        result = await queue._maybe_dead_letter(
            client, b'1-0', {'project_id': 'p1'}
        )
        self.assertTrue(result)
        client.xadd.assert_awaited_once()
        client.xack.assert_awaited_once()

    async def test_dead_letter_marks_the_project_failed(self) -> None:
        client = mock.AsyncMock()
        client.xpending_range = mock.AsyncMock(
            return_value=[{'times_delivered': queue.MAX_DELIVERIES}]
        )
        db = mock.AsyncMock()
        with (
            mock.patch.object(queue, '_process_message') as process,
            mock.patch.object(
                queue, 'set_status', mock.AsyncMock()
            ) as set_status,
        ):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1', b'requested_by': b'u1'})],
                db,
                'c1',
                check_dlq=True,
            )
        process.assert_not_called()
        set_status.assert_awaited_once()
        self.assertEqual((db, 'p1'), set_status.await_args.args)
        self.assertEqual('failed', set_status.await_args.kwargs['status'])
        self.assertEqual('u1', set_status.await_args.kwargs['requested_by'])
        self.assertTrue(set_status.await_args.kwargs['only_if_pending'])

    async def test_rate_limited_pauses_without_ack_or_dlq(self) -> None:
        client = mock.AsyncMock()
        retry_at = time.time() + 1800
        with mock.patch.object(
            queue,
            '_process_message',
            mock.AsyncMock(side_effect=PluginRateLimited(retry_at=retry_at)),
        ):
            await queue._handle_entries(
                client,
                [
                    (b'1-0', {b'project_id': b'p1'}),
                    (b'2-0', {b'project_id': b'p2'}),
                ],
                mock.AsyncMock(),
                'w',
            )
        # Pause marker set; message left pending (no ack), not
        # dead-lettered, and the batch stopped before the sibling job.
        client.set.assert_awaited_once()
        self.assertEqual(queue.PAUSE_KEY, client.set.await_args.args[0])
        client.xack.assert_not_called()
        client.xadd.assert_not_called()


class PauseTests(unittest.IsolatedAsyncioTestCase):
    async def test_paused_remaining_future_and_past(self) -> None:
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(
            return_value=str(time.time() + 120).encode()
        )
        self.assertGreater(await queue._paused_remaining(client), 60)
        client.get = mock.AsyncMock(return_value=str(time.time() - 5).encode())
        self.assertEqual(0.0, await queue._paused_remaining(client))

    async def test_paused_remaining_absent_is_zero(self) -> None:
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(return_value=None)
        self.assertEqual(0.0, await queue._paused_remaining(client))

    async def test_consume_loop_honors_pause_and_skips_read(self) -> None:
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(
            return_value=str(time.time() + 300).encode()
        )
        stop = mock.Mock()
        # Paused this tick -> sleep, then stop the loop before any read.
        stop.is_set = mock.Mock(side_effect=[False, True])
        with mock.patch.object(queue.asyncio, 'sleep', mock.AsyncMock()):
            await queue.consume_deployment_sync(
                client, mock.AsyncMock(), consumer='w', stop=stop
            )
        client.xreadgroup.assert_not_called()
        client.xautoclaim.assert_not_called()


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
            await queue.consume_deployment_sync(
                client, mock.AsyncMock(), consumer='w', stop=stop
            )
        self.assertEqual(2, client.xgroup_create.await_count)
        self.assertEqual('0', client.xgroup_create.await_args.kwargs['id'])


class ReadOneAtATimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_and_claims_one_entry_at_a_time(self) -> None:
        # SYN-6: an entry that waits in a batch has no claim renewal.
        client = mock.AsyncMock()
        client.get = mock.AsyncMock(return_value=None)
        client.xautoclaim = mock.AsyncMock(return_value=[b'0-0', []])
        client.xreadgroup = mock.AsyncMock(return_value=[])
        stop = mock.Mock()
        stop.is_set = mock.Mock(side_effect=[False, True])
        await queue.consume_deployment_sync(
            client, mock.AsyncMock(), consumer='w', stop=stop
        )
        self.assertEqual(1, client.xautoclaim.await_args.kwargs['count'])
        self.assertEqual(1, client.xreadgroup.await_args.kwargs['count'])


class RateLimitDeliveryCountTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_resets_the_delivery_count(self) -> None:
        # SYN-5: a rate-limit pause must not count toward MAX_DELIVERIES.
        client = mock.AsyncMock()
        with mock.patch.object(
            queue,
            '_process_message',
            mock.AsyncMock(side_effect=PluginRateLimited(retry_at=0.0)),
        ):
            await queue._handle_entries(
                client,
                [(b'1-0', {b'project_id': b'p1'})],
                mock.AsyncMock(),
                'w',
            )
        client.xclaim.assert_awaited_once()
        kwargs = client.xclaim.await_args.kwargs
        self.assertEqual([b'1-0'], kwargs['message_ids'])
        self.assertEqual(0, kwargs['retrycount'])
        client.xack.assert_not_called()


class LiveRateLimitTests(unittest.IsolatedAsyncioTestCase):
    """SYN-5 against a real Valkey: 3 rate limits, then the job runs."""

    async def asyncSetUp(self) -> None:
        url = os.environ.get('VALKEY_URL')
        if not url:
            self.skipTest('VALKEY_URL is not set')
        self.client = valkey.Valkey.from_url(url)
        self.stream = f'test:{uuid.uuid4().hex}'
        for name, value in (
            ('STREAM', self.stream),
            ('DLQ', f'{self.stream}:dlq'),
            ('PAUSE_KEY', f'{self.stream}:paused-until'),
            ('CLAIM_IDLE_MS', 0),
        ):
            patcher = mock.patch.object(queue, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await self.client.delete(
            self.stream, f'{self.stream}:dlq', f'{self.stream}:paused-until'
        )
        await self.client.aclose()

    async def test_three_rate_limits_do_not_dead_letter(self) -> None:
        await streams.ensure_group(self.client, queue.STREAM, queue.GROUP)
        await self.client.xadd(self.stream, {'project_id': 'p1'})
        process = mock.AsyncMock(
            side_effect=[PluginRateLimited(retry_at=0.0)] * 3 + [None]
        )
        with (
            mock.patch.object(queue, '_process_message', process),
            mock.patch.object(queue, 'set_status', mock.AsyncMock()),
        ):
            entries = await self.client.xreadgroup(
                queue.GROUP, 'w', {self.stream: '>'}, count=1
            )
            await queue._handle_entries(
                self.client, entries[0][1], mock.AsyncMock(), 'w'
            )
            for _ in range(3):
                stale = await streams.claim_stale(
                    self.client, queue.STREAM, queue.GROUP, 'w', 0
                )
                await queue._handle_entries(
                    self.client, stale, mock.AsyncMock(), 'w', check_dlq=True
                )
        self.assertEqual(4, process.await_count)
        self.assertEqual(0, await self.client.xlen(f'{self.stream}:dlq'))
        pending = await self.client.xpending(self.stream, queue.GROUP)
        self.assertEqual(0, pending['pending'])
