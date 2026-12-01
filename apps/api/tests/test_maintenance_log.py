"""Tests for the maintenance activity log writer."""

from __future__ import annotations

import asyncio
import logging
import sys
import unittest
from unittest import mock

from imbi.api.maintenance import log


def _item_log() -> log.ItemLog:
    return log.ItemLog(
        'op',
        'run1',
        'attempt1',
        'p1',
        'p1',
        'proj',
        'admin',
        organization_id='',
    )


class SanitizeDetailTests(unittest.TestCase):
    def test_empty_detail_stays_empty(self) -> None:
        self.assertEqual({}, log._sanitize_detail({}))

    def test_unserializable_values_become_strings(self) -> None:
        detail = log._sanitize_detail({'when': object()})
        self.assertIsInstance(detail['when'], str)

    def test_oversized_detail_is_dropped_for_a_marker(self) -> None:
        detail = log._sanitize_detail({'blob': 'x' * (log.MAX_DETAIL_BYTES)})
        self.assertEqual({'_truncated': True}, detail)


class ItemLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(log, '_write', mock.AsyncMock())
        self.write = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_record_buffers_without_writing(self) -> None:
        item = _item_log()
        item.record('succeeded', 'normalize', 'Normalized 3 committishes')
        self.assertEqual(1, item.buffered)
        self.write.assert_not_awaited()

    async def test_flush_writes_every_buffered_row_at_once(self) -> None:
        item = _item_log()
        item.record('succeeded', 'normalize')
        item.record('failed', 'merge', 'Tag resolution failed')
        item.attempt('failed', 'Operation failed.', 12)
        await item.flush()
        self.write.assert_awaited_once()
        rows = self.write.await_args.args[0]
        self.assertEqual(3, len(rows))
        self.assertEqual(
            ['activity', 'activity', 'attempt'], [r.event_type for r in rows]
        )
        self.assertEqual(12, rows[2].duration_ms)

    async def test_flush_clears_the_buffer(self) -> None:
        item = _item_log()
        item.record('succeeded', 'normalize')
        await item.flush()
        await item.flush()
        self.assertEqual(0, item.buffered)
        self.write.assert_awaited_once()

    async def test_rows_carry_the_item_identity(self) -> None:
        item = _item_log()
        item.record('skipped', 'resync', 'No deployment integration')
        await item.flush()
        row = self.write.await_args.args[0][0]
        self.assertEqual('run1', row.run_id)
        self.assertEqual('attempt1', row.attempt_id)
        self.assertEqual('p1', row.item_id)
        self.assertEqual('p1', row.project_id)
        self.assertEqual('proj', row.project_slug)
        self.assertEqual('admin', row.started_by)
        self.assertEqual('op', row.slug)

    async def test_a_long_message_is_truncated(self) -> None:
        item = _item_log()
        item.record('failed', 'merge', 'x' * (log.MAX_MESSAGE_LEN + 100))
        await item.flush()
        row = self.write.await_args.args[0][0]
        self.assertEqual(log.MAX_MESSAGE_LEN, len(row.message))

    async def test_detail_lands_on_the_row(self) -> None:
        item = _item_log()
        item.record('succeeded', 'merge', survivor='r1', folded=2)
        await item.flush()
        row = self.write.await_args.args[0][0]
        self.assertEqual({'survivor': 'r1', 'folded': 2}, row.detail)

    async def test_a_non_project_item_leaves_project_id_empty(self) -> None:
        item = log.ItemLog(
            'search-reindex', 'run1', 'a1', 'Project:n1', organization_id=''
        )
        item.attempt('succeeded')
        await item.flush()
        row = self.write.await_args.args[0][0]
        self.assertEqual('Project:n1', row.item_id)
        self.assertEqual('', row.project_id)


class RecordRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(log, '_write', mock.AsyncMock())
        self.write = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_run_row_carries_the_counters(self) -> None:
        await log.record_run(
            'op', 'run1', 'completed', 'admin', total=5, failed=1
        )
        row = self.write.await_args.args[0][0]
        self.assertEqual('run', row.event_type)
        self.assertEqual('completed', row.disposition)
        self.assertEqual('admin', row.started_by)
        self.assertEqual({'total': 5, 'failed': 1}, row.detail)
        self.assertEqual('', row.attempt_id)


class ItemRowCapTests(unittest.IsolatedAsyncioTestCase):
    """One work item cannot buffer an insert nobody can hold."""

    def setUp(self) -> None:
        patcher = mock.patch.object(log, '_write', mock.AsyncMock())
        self.write = patcher.start()
        self.addCleanup(patcher.stop)

    def test_activity_rows_stop_at_the_cap(self) -> None:
        item = _item_log()
        for _ in range(log.MAX_ITEM_ROWS + 25):
            item.record('failed', 'sbom-mismatch')
        self.assertEqual(log.MAX_ITEM_ROWS, item.buffered)

    def test_the_attempt_row_says_what_was_dropped(self) -> None:
        item = _item_log()
        for _ in range(log.MAX_ITEM_ROWS + 25):
            item.record('failed', 'sbom-mismatch')
        item.attempt('succeeded')
        self.assertEqual(log.MAX_ITEM_ROWS + 1, item.buffered)
        self.assertEqual(25, item._rows[-1].detail['_dropped_activity_rows'])

    def test_the_attempt_row_is_never_dropped(self) -> None:
        item = _item_log()
        for _ in range(log.MAX_ITEM_ROWS):
            item.record('failed', 'sbom-mismatch')
        item.attempt('succeeded')
        self.assertEqual('attempt', item._rows[-1].event_type)

    def test_an_uncapped_item_carries_no_marker(self) -> None:
        item = _item_log()
        item.record('succeeded', 'normalize')
        item.attempt('succeeded')
        self.assertNotIn('_dropped_activity_rows', item._rows[-1].detail)

    async def test_the_count_resets_with_the_buffer(self) -> None:
        item = _item_log()
        for _ in range(log.MAX_ITEM_ROWS + 5):
            item.record('failed', 'sbom-mismatch')
        await item.flush()
        item.record('succeeded', 'normalize')
        item.attempt('succeeded')
        self.assertNotIn('_dropped_activity_rows', item._rows[-1].detail)


class BestEffortConstructionTests(unittest.IsolatedAsyncioTestCase):
    """Building a row must not fail the work that logged it."""

    def setUp(self) -> None:
        patcher = mock.patch.object(log, '_write', mock.AsyncMock())
        self.write = patcher.start()
        self.addCleanup(patcher.stop)
        sanitize = mock.patch.object(
            log, '_sanitize_detail', side_effect=RuntimeError('nope')
        )
        sanitize.start()
        self.addCleanup(sanitize.stop)

    async def test_record_drops_the_row_instead_of_raising(self) -> None:
        item = _item_log()
        item.record('succeeded', 'normalize', 'ok', count=1)
        self.assertEqual(0, item.buffered)

    async def test_attempt_drops_the_row_instead_of_raising(self) -> None:
        item = _item_log()
        item.attempt('succeeded', 'ok', 12, count=1)
        self.assertEqual(0, item.buffered)
        await item.flush()
        self.write.assert_not_awaited()

    async def test_record_run_drops_the_row_instead_of_raising(self) -> None:
        await log.record_run('op', 'run1', 'completed', 'admin', total=5)
        self.write.assert_not_awaited()


class WriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_rows_is_not_a_publish(self) -> None:
        with mock.patch.object(log.iggy, 'publish') as publish:
            await log._write([])
        publish.assert_not_called()

    async def test_a_publish_failure_is_swallowed(self) -> None:
        item = _item_log()
        item.attempt('succeeded')
        with mock.patch.object(
            log.iggy,
            'publish',
            mock.AsyncMock(side_effect=RuntimeError('iggy down')),
        ):
            await item.flush()

    async def test_a_stalled_publish_times_out(self) -> None:
        async def _stall(*_args: object, **_kwargs: object) -> None:
            await asyncio.sleep(60)

        item = _item_log()
        item.attempt('succeeded')
        with (
            mock.patch.object(log, 'WRITE_TIMEOUT_SECONDS', 0.01),
            mock.patch.object(log.iggy, 'publish', _stall),
        ):
            await item.flush()
        self.assertEqual(0, item.buffered)

    async def test_rows_go_to_the_maintenance_topic(self) -> None:
        item = _item_log()
        item.attempt('succeeded')
        with mock.patch.object(
            log.iggy, 'publish', mock.AsyncMock()
        ) as publish:
            await item.flush()
        self.assertEqual(
            (log.TABLE, 'maintenance'), publish.await_args.args[:2]
        )


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.handler = log.CaptureHandler(logging.INFO)

    def _emit(self, name: str = 'imbi.api.x', **fields: object) -> None:
        self.handler.handle(
            logging.makeLogRecord(
                {'name': name, 'levelno': logging.INFO, 'levelname': 'INFO'}
                | fields
            )
        )

    async def test_records_only_inside_the_block(self) -> None:
        item = _item_log()
        self._emit(msg='before the block')
        with log.capturing(item):
            self._emit(msg='synced %d records', args=(3,))
            try:
                raise ValueError('bad tag')
            except ValueError:
                self._emit(
                    msg='merge failed',
                    levelno=logging.ERROR,
                    levelname='ERROR',
                    exc_info=sys.exc_info(),
                )
        self._emit(msg='after the block')
        self.assertEqual(
            [
                ('info', 'imbi.api.x', 'synced 3 records'),
                ('error', 'imbi.api.x', 'merge failed (ValueError)'),
            ],
            [(r.disposition, r.action, r.message) for r in item.rows],
        )

    async def test_scrubs_credentials_from_the_message(self) -> None:
        item = _item_log()
        with log.capturing(item):
            self._emit(msg='GET %s failed', args=('https://x.test/?token=s3',))
        self.assertNotIn('s3', item.rows[0].message)

    async def test_an_exception_argument_shows_only_its_type(self) -> None:
        item = _item_log()
        with log.capturing(item):
            self._emit(msg='sync failed: %s', args=(ValueError('body'),))
            self._emit(msg='%(err)s', args={'err': KeyError('body')})
        self.assertEqual(
            ['sync failed: <ValueError>', '<KeyError>'],
            [r.message for r in item.rows],
        )

    async def test_ignores_its_own_module(self) -> None:
        item = _item_log()
        with log.capturing(item):
            self._emit(name=log.__name__, msg='row dropped')
        self.assertEqual(0, item.buffered)

    async def test_tasks_the_operation_creates_are_captured(self) -> None:
        logger = logging.getLogger('imbi.api.tests.capture')
        logger.addHandler(self.handler)
        self.addCleanup(logger.removeHandler, self.handler)
        # A worker test may have installed the real handler on ``imbi``;
        # propagating to it would capture the record twice.
        logger.propagate = False
        self.addCleanup(setattr, logger, 'propagate', True)

        async def child() -> None:
            logger.warning('from a child task')

        item = _item_log()
        with log.capturing(item):
            await asyncio.create_task(child())
        self.assertEqual(['from a child task'], [r.message for r in item.rows])
