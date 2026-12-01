"""Tests for git-notes drift ingestion."""

from __future__ import annotations

import datetime
import typing
import unittest
from unittest import mock

import fastapi
import httpx

from imbi.api import drift
from imbi.common import graph
from imbi.common.plugins import base
from imbi.common.plugins import errors as plugin_errors

FULL_SHA = 'abc1234' + 'f' * 33


class ParseNoteTests(unittest.TestCase):
    def test_true_and_false_verdicts(self) -> None:
        self.assertIs(True, drift.parse_note('{"drift_detected": true}'))
        self.assertIs(False, drift.parse_note('{"drift_detected": false}'))

    def test_unknown_keys_are_ignored(self) -> None:
        self.assertIs(
            True,
            drift.parse_note('{"drift_detected": true, "run": 42}'),
        )

    def test_invalid_json_is_none(self) -> None:
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            self.assertIsNone(drift.parse_note('not json {'))

    def test_non_object_is_none(self) -> None:
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            self.assertIsNone(drift.parse_note('[true]'))

    def test_non_boolean_verdict_is_none(self) -> None:
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            self.assertIsNone(drift.parse_note('{"drift_detected": "yes"}'))

    def test_missing_key_is_none(self) -> None:
        self.assertIsNone(drift.parse_note('{"something_else": true}'))

    def test_no_note_is_none(self) -> None:
        self.assertIsNone(drift.parse_note(None))


class ParseNoteVerdictTests(unittest.TestCase):
    def test_paths_ride_along_with_the_verdict(self) -> None:
        verdict = drift.parse_note_verdict(
            '{"drift_detected": true, "drift_paths": ["a.py", "b.py"]}'
        )
        self.assertIs(True, verdict.drift_detected)
        self.assertEqual(['a.py', 'b.py'], verdict.paths)

    def test_absent_paths_are_empty(self) -> None:
        self.assertEqual(
            [], drift.parse_note_verdict('{"drift_detected": true}').paths
        )

    def test_malformed_paths_do_not_discard_the_verdict(self) -> None:
        verdict = drift.parse_note_verdict(
            '{"drift_detected": true, "drift_paths": "a.py"}'
        )
        self.assertIs(True, verdict.drift_detected)
        self.assertEqual([], verdict.paths)

    def test_non_string_path_entries_are_dropped(self) -> None:
        verdict = drift.parse_note_verdict(
            '{"drift_detected": true, "drift_paths": ["a.py", 7, null]}'
        )
        self.assertEqual(['a.py'], verdict.paths)

    def test_a_false_verdict_carries_no_paths(self) -> None:
        # Nothing worth acting on has no drifting paths, so a false note
        # carrying some is malformed and its paths mean nothing.
        verdict = drift.parse_note_verdict(
            '{"drift_detected": false, "drift_paths": ["a.py"]}'
        )
        self.assertIs(False, verdict.drift_detected)
        self.assertEqual([], verdict.paths)

    def test_no_verdict_carries_no_paths(self) -> None:
        verdict = drift.parse_note_verdict('{"drift_paths": ["a.py"]}')
        self.assertIsNone(verdict.drift_detected)
        self.assertEqual([], verdict.paths)


class RecordVerdictsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.publish = mock.AsyncMock()
        patcher = mock.patch.object(drift.iggy, 'publish_rows', self.publish)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_writes_one_row_per_verdict(self) -> None:
        written = await drift.record_verdicts(
            'p1',
            {
                FULL_SHA.upper(): drift.NoteVerdict(True, ['a.py']),
                'e' * 40: drift.NoteVerdict(False, []),
            },
        )
        self.assertEqual(2, written)
        stream, topic, rows = self.publish.await_args.args
        self.assertEqual(drift.VERDICT_TABLE, stream)
        self.assertEqual('drift', topic)
        # The SHA is lowercased so it joins ``imbi.commits``.
        self.assertEqual(FULL_SHA, rows[0]['sha'])
        self.assertEqual(True, rows[0]['drift_detected'])
        self.assertEqual(['a.py'], rows[0]['paths'])

    async def test_absent_verdict_writes_no_row(self) -> None:
        written = await drift.record_verdicts(
            'p1', {FULL_SHA: drift.NoteVerdict(None, [])}
        )
        self.assertEqual(0, written)
        self.publish.assert_not_awaited()

    async def test_a_clickhouse_failure_answers_none_not_zero(self) -> None:
        # None, not 0: a caller must be able to tell a failed write from
        # a ref that legitimately had nothing to write.
        self.publish.side_effect = RuntimeError('boom')
        with self.assertLogs(drift.LOGGER, level='ERROR'):
            written = await drift.record_verdicts(
                'p1', {FULL_SHA: drift.NoteVerdict(True, [])}
            )
        self.assertIsNone(written)


class KnownVerdictsTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_ci_notes_count(self) -> None:
        # A commit the drift classifier answered still has its note
        # read, and the classifier's verdict never stamps a Release.
        with mock.patch.object(
            drift.clickhouse, 'query', mock.AsyncMock(return_value=[])
        ) as query:
            await drift.known_verdicts('p1')
        self.assertIn("source = 'note'", query.await_args.args[0])


class VerdictsByShaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.query = mock.AsyncMock(return_value=[])
        patcher = mock.patch.object(drift.clickhouse, 'query', new=self.query)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_maps_verdicts_by_lowercase_sha(self) -> None:
        self.query.return_value = [
            {'sha': FULL_SHA, 'drift_detected': True},
            {'sha': 'e' * 40, 'drift_detected': False},
        ]
        verdicts = await drift.verdicts_by_sha(
            'p1', [FULL_SHA.upper(), 'e' * 40, 'unanswered' + 'a' * 30]
        )
        self.assertEqual({FULL_SHA: True, 'e' * 40: False}, verdicts)
        # The queried shas are lowercased to join the verdict table.
        tables = self.query.await_args.kwargs['tables']
        self.assertIn(FULL_SHA, tables['shas'])

    async def test_no_shas_asks_nothing(self) -> None:
        self.assertEqual({}, await drift.verdicts_by_sha('p1', []))
        self.assertEqual({}, await drift.verdicts_by_sha('p1', ['']))
        self.query.assert_not_awaited()

    async def test_a_clickhouse_failure_answers_empty(self) -> None:
        # {} is the fail-closed default: every commit keeps "no verdict"
        # and displays as drifted, rather than the commit list erroring.
        self.query.side_effect = RuntimeError('boom')
        with self.assertLogs(drift.LOGGER, level='ERROR'):
            verdicts = await drift.verdicts_by_sha('p1', [FULL_SHA])
        self.assertEqual({}, verdicts)


class BackfillVerdictsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        # Not yet backfilled.
        self.db.execute.return_value = [{'at': None}]
        self.handler = mock.AsyncMock()
        self.resolve = mock.AsyncMock(
            return_value=(self.handler, mock.Mock(), {'access_token': 't'})
        )
        patcher = mock.patch(
            'imbi.api.endpoints.project_deployments'
            '.resolve_deployment_capability',
            self.resolve,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.record = mock.AsyncMock(return_value=2)
        record_patcher = mock.patch.object(
            drift, 'record_verdicts', self.record
        )
        record_patcher.start()
        self.addCleanup(record_patcher.stop)
        org_patcher = mock.patch(
            'imbi.api.endpoints._helpers.lookup_project_organization_id',
            mock.AsyncMock(return_value='org-1'),
        )
        org_patcher.start()
        self.addCleanup(org_patcher.stop)

    @staticmethod
    def _listing(complete: bool = True) -> base.NotesListing:
        return base.NotesListing(
            {
                FULL_SHA: '{"drift_detected": true, "drift_paths": ["a.py"]}',
                'e' * 40: '{"drift_detected": false}',
            },
            complete,
        )

    def _marked(self) -> bool:
        """Whether the run stamped ``Project.drift_verdicts_at``."""
        return any(
            'drift_verdicts_at' in str(call.args[0])
            and 'SET' in str(call.args[0])
            for call in self.db.execute.await_args_list
        )

    async def test_records_every_note_and_marks_the_project(self) -> None:
        self.handler.list_commit_notes.return_value = self._listing()
        recorded = await drift.backfill_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(2, recorded)
        self.assertEqual(
            'imbi-drift',
            self.handler.list_commit_notes.await_args.kwargs['namespace'],
        )
        self.assertEqual(
            'org-1', self.record.await_args.kwargs['organization_id']
        )
        self.assertTrue(self._marked())

    async def test_a_marked_project_is_not_read_again(self) -> None:
        self.db.execute.return_value = [{'at': '2026-08-20T00:00:00+00:00'}]
        recorded = await drift.backfill_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(0, recorded)
        self.handler.list_commit_notes.assert_not_awaited()

    async def test_a_webhook_row_does_not_pass_for_a_backfill(self) -> None:
        # The webhook writes a verdict on the first push after deploy, so
        # a stored row says nothing about whether history was read. Only
        # the marker does, and it is absent here.
        self.handler.list_commit_notes.return_value = self._listing()
        recorded = await drift.backfill_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(2, recorded)
        self.handler.list_commit_notes.assert_awaited_once()

    async def test_an_incomplete_listing_still_records_but_is_unmarked(
        self,
    ) -> None:
        self.handler.list_commit_notes.return_value = self._listing(False)
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            recorded = await drift.backfill_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        # What was read is kept; the job is simply not called done.
        self.assertEqual(2, recorded)
        self.assertFalse(self._marked())

    async def test_a_failed_write_raises_and_leaves_it_unmarked(
        self,
    ) -> None:
        # The listing was whole, but nothing reached ClickHouse. Marking
        # here would lose every one of these verdicts permanently, and
        # returning zero would report the outage as "nothing to do".
        self.handler.list_commit_notes.return_value = self._listing()
        self.record.return_value = None
        with self.assertRaises(RuntimeError):
            await drift.backfill_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        self.assertFalse(self._marked())

    async def test_a_ref_with_no_notes_is_still_finished(self) -> None:
        # Zero rows written, but nothing failed: mark it, or the tree is
        # re-read on every sweep forever.
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {}, True
        )
        self.record.return_value = 0
        recorded = await drift.backfill_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(0, recorded)
        self.assertTrue(self._marked())

    async def test_no_capability_is_none(self) -> None:
        self.resolve.side_effect = fastapi.HTTPException(status_code=404)
        self.assertIsNone(
            await drift.backfill_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        )

    async def test_notes_unsupported_is_none(self) -> None:
        self.handler.list_commit_notes.side_effect = NotImplementedError
        self.assertIsNone(
            await drift.backfill_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        )
        self.assertFalse(self._marked())

    async def test_other_http_errors_propagate(self) -> None:
        self.resolve.side_effect = fastapi.HTTPException(status_code=500)
        with self.assertRaises(fastapi.HTTPException):
            await drift.backfill_verdicts(
                self.db, org_slug='org', project_id='p1'
            )


class ApplyNoteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        patcher = mock.patch(
            'imbi.api.endpoints.project_deployments.resolve_drift_blocker',
            new_callable=mock.AsyncMock,
        )
        self.sync_blocker = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_stamps_every_matching_release(self) -> None:
        self.db.execute.side_effect = [
            [
                {'id': '"rel-1"', 'tag': '"v1.0.0"'},
                {'id': '"rel-2"', 'tag': None},
            ],
            [{'id': '"rel-1"'}],
            [{'id': '"rel-2"'}],
        ]
        updated = await drift.apply_note(
            self.db,
            org_slug='org',
            project_id='p1',
            full_sha=FULL_SHA,
            body='{"drift_detected": true}',
        )
        self.assertEqual(2, updated)
        lookup = self.db.execute.await_args_list[0]
        self.assertEqual('abc1234', lookup.args[1]['committish'])
        set_calls = self.db.execute.await_args_list[1:]
        self.assertEqual(
            ['rel-1', 'rel-2'],
            [call.args[1]['release_id'] for call in set_calls],
        )
        for call in set_calls:
            self.assertIs(True, call.args[1]['value'])
            self.assertIn('drift_checked_at', call.args[0])
        # Only the tagged release gets the blocker cleanup.
        self.sync_blocker.assert_awaited_once()
        kwargs = self.sync_blocker.await_args.kwargs
        self.assertEqual('v1.0.0', kwargs['tag'])
        self.assertNotIn('drift_detected', kwargs)

    async def test_invalid_note_stamps_null_without_failing(self) -> None:
        self.db.execute.side_effect = [
            [{'id': '"rel-1"', 'tag': '"v1.0.0"'}],
            [{'id': '"rel-1"'}],
        ]
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            updated = await drift.apply_note(
                self.db,
                org_slug='org',
                project_id='p1',
                full_sha=FULL_SHA,
                body='definitely not json',
            )
        self.assertEqual(1, updated)
        set_call = self.db.execute.await_args_list[1]
        self.assertIsNone(set_call.args[1]['value'])
        # A null verdict still reaches the blocker cleanup.
        self.sync_blocker.assert_awaited_once()

    async def test_failed_cleanup_leaves_the_verdict_unstamped(
        self,
    ) -> None:
        self.db.execute.side_effect = [
            [{'id': '"rel-1"', 'tag': '"v1.0.0"'}],
        ]
        self.sync_blocker.side_effect = RuntimeError('graph down')
        with self.assertRaises(RuntimeError):
            await drift.apply_note(
                self.db,
                org_slug='org',
                project_id='p1',
                full_sha=FULL_SHA,
                body='{"drift_detected": true}',
            )
        # Only the lookup ran: with no verdict stamped, the Release stays
        # unanswered and the next sweep retries the cleanup.
        self.assertEqual(1, self.db.execute.await_count)

    async def test_no_matching_release_is_zero(self) -> None:
        self.db.execute.return_value = []
        self.db.execute.side_effect = None
        updated = await drift.apply_note(
            self.db,
            org_slug='org',
            project_id='p1',
            full_sha=FULL_SHA,
            body='{"drift_detected": false}',
        )
        self.assertEqual(0, updated)
        self.sync_blocker.assert_not_awaited()


class ApplyNotesDiffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        self.handler = mock.AsyncMock()
        patcher = mock.patch(
            'imbi.api.endpoints.project_deployments'
            '.resolve_deployment_capability',
            new_callable=mock.AsyncMock,
            return_value=(self.handler, mock.Mock(), {'access_token': 't'}),
        )
        self.resolve = patcher.start()
        self.addCleanup(patcher.stop)
        self.record = mock.AsyncMock(return_value=0)
        record_patcher = mock.patch.object(
            drift, 'record_verdicts', self.record
        )
        record_patcher.start()
        self.addCleanup(record_patcher.stop)

    async def test_records_the_verdicts_it_diffed(self) -> None:
        self.handler.diff_commit_notes.return_value = {
            FULL_SHA: '{"drift_detected": true, "drift_paths": ["a.py"]}',
        }
        with mock.patch.object(
            drift, 'apply_note', new_callable=mock.AsyncMock, return_value=0
        ):
            await drift.apply_notes_diff(
                self.db,
                org_slug='org',
                project_id='p1',
                before='a' * 40,
                after='b' * 40,
            )
        project_id, verdicts = self.record.await_args.args
        self.assertEqual('p1', project_id)
        self.assertEqual(drift.NoteVerdict(True, ['a.py']), verdicts[FULL_SHA])

    async def test_applies_each_changed_note(self) -> None:
        self.handler.diff_commit_notes.return_value = {
            FULL_SHA: '{"drift_detected": true}',
            'e' * 40: None,
        }
        with mock.patch.object(
            drift, 'apply_note', new_callable=mock.AsyncMock, return_value=1
        ) as apply_note:
            updated = await drift.apply_notes_diff(
                self.db,
                org_slug='org',
                project_id='p1',
                before='a' * 40,
                after='b' * 40,
            )
        self.assertEqual(2, updated)
        self.assertEqual(2, apply_note.await_count)
        diff_kwargs = self.handler.diff_commit_notes.await_args.kwargs
        self.assertEqual('imbi-drift', diff_kwargs['namespace'])
        self.assertEqual('a' * 40, diff_kwargs['before'])
        self.assertEqual('b' * 40, diff_kwargs['after'])

    async def test_one_bad_note_does_not_stop_the_rest(self) -> None:
        self.handler.diff_commit_notes.return_value = {
            'e' * 40: '{"drift_detected": true}',
            FULL_SHA: '{"drift_detected": false}',
        }
        apply_note = mock.AsyncMock(side_effect=[RuntimeError('boom'), 1])
        with (
            mock.patch.object(drift, 'apply_note', apply_note),
            self.assertLogs(drift.LOGGER, level='ERROR'),
        ):
            updated = await drift.apply_notes_diff(
                self.db,
                org_slug='org',
                project_id='p1',
                before='a' * 40,
                after='b' * 40,
            )
        self.assertEqual(1, updated)
        self.assertEqual(2, apply_note.await_count)

    async def test_unsupported_plugin_propagates(self) -> None:
        self.handler.diff_commit_notes.side_effect = NotImplementedError
        with self.assertRaises(NotImplementedError):
            await drift.apply_notes_diff(
                self.db,
                org_slug='org',
                project_id='p1',
                before='a' * 40,
                after='b' * 40,
            )


class SweepProjectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        self.handler = mock.AsyncMock()
        self.resolve = mock.AsyncMock(
            return_value=(self.handler, mock.Mock(), {'access_token': 't'})
        )
        for target, replacement in (
            (
                'imbi.api.endpoints.project_deployments'
                '.resolve_deployment_capability',
                self.resolve,
            ),
            (
                'imbi.api.endpoints.project_deployments.resolve_drift_blocker',
                mock.AsyncMock(),
            ),
            (
                'imbi.api.endpoints._helpers.lookup_project_organization_id',
                mock.AsyncMock(return_value='org-1'),
            ),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _rows(self) -> list[dict[str, typing.Any]]:
        return [
            {'id': '"rel-1"', 'tag': '"v1.0.0"', 'committish': '"abc1234"'},
            {'id': '"rel-2"', 'tag': None, 'committish': '"def5678"'},
        ]

    async def test_stamps_unanswered_releases(self) -> None:
        self.db.execute.side_effect = [
            self._rows(),
            [{'id': '"rel-1"'}],
            [{'id': '"rel-2"'}],
        ]
        self.handler.get_commit_note.side_effect = [
            '{"drift_detected": true}',
            None,
        ]
        stamped = await drift.sweep_project(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(2, stamped)
        # "Looked, no note" still stamps drift_checked_at with a null
        # verdict -- distinguishable from "never looked".
        second_set = self.db.execute.await_args_list[2]
        self.assertIsNone(second_set.args[1]['value'])

    async def test_nothing_unanswered_short_circuits(self) -> None:
        self.db.execute.return_value = []
        stamped = await drift.sweep_project(
            self.db, org_slug='org', project_id='p1'
        )
        self.assertEqual(0, stamped)
        self.resolve.assert_not_awaited()

    async def test_no_capability_is_none(self) -> None:
        self.db.execute.return_value = self._rows()
        for status_code in (400, 404):
            self.resolve.side_effect = fastapi.HTTPException(
                status_code=status_code, detail='nope'
            )
            self.assertIsNone(
                await drift.sweep_project(
                    self.db, org_slug='org', project_id='p1'
                )
            )

    async def test_notes_unsupported_is_none(self) -> None:
        self.db.execute.return_value = self._rows()
        self.handler.get_commit_note.side_effect = NotImplementedError
        self.assertIsNone(
            await drift.sweep_project(self.db, org_slug='org', project_id='p1')
        )

    async def test_recheck_backoff_governs_the_lookup(self) -> None:
        # The filtering itself happens in Cypher; the contract this
        # guards is that the query excludes recently-checked releases
        # and asks about never-checked ones first, with the cutoff
        # derived from RECHECK_AFTER.
        self.db.execute.return_value = []
        now = datetime.datetime(2026, 8, 18, 12, tzinfo=datetime.UTC)
        await drift.sweep_project(
            self.db, org_slug='org', project_id='p1', now=now
        )
        query, params = self.db.execute.await_args.args[:2]
        self.assertIn('r.drift_checked_at IS NULL', query)
        self.assertIn('r.drift_checked_at < {cutoff}', query)
        self.assertIn("COALESCE(r.drift_checked_at, '') ASC", query)
        self.assertEqual(
            (now - drift.RECHECK_AFTER).isoformat(), params['cutoff']
        )

    async def test_rate_limit_propagates_and_stops_the_sweep(self) -> None:
        # PluginRateLimited must reach the maintenance worker so the
        # project is requeued -- swallowing it would hammer the
        # remaining releases against a throttled remote.
        self.db.execute.return_value = self._rows()
        self.handler.get_commit_note.side_effect = (
            plugin_errors.PluginRateLimited(retry_at=1234.0)
        )
        with self.assertRaises(plugin_errors.PluginRateLimited):
            await drift.sweep_project(self.db, org_slug='org', project_id='p1')
        # Only the release lookup ran; nothing was stamped.
        self.assertEqual(1, self.db.execute.await_count)

    async def test_remote_error_skips_the_release(self) -> None:
        self.db.execute.side_effect = [
            self._rows(),
            [{'id': '"rel-2"'}],
        ]
        self.handler.get_commit_note.side_effect = [
            RuntimeError('remote unhappy'),
            '{"drift_detected": false}',
        ]
        with self.assertLogs(drift.LOGGER, level='ERROR'):
            stamped = await drift.sweep_project(
                self.db, org_slug='org', project_id='p1'
            )
        self.assertEqual(1, stamped)

    async def test_unknown_committish_skips_with_a_warning(self) -> None:
        # The remote cannot resolve the SHA (404/422): an expected
        # answer, so a warning and not an error for Sentry.
        request = httpx.Request('GET', 'https://api.github.test/x')
        for status in (404, 422):
            with self.subTest(status=status):
                self.db.execute.side_effect = [
                    self._rows(),
                    [{'id': '"rel-2"'}],
                ]
                self.handler.get_commit_note.side_effect = [
                    httpx.HTTPStatusError(
                        'nope',
                        request=request,
                        response=httpx.Response(status, request=request),
                    ),
                    '{"drift_detected": false}',
                ]
                with self.assertLogs(drift.LOGGER, level='WARNING') as logs:
                    stamped = await drift.sweep_project(
                        self.db, org_slug='org', project_id='p1'
                    )
                self.assertEqual(1, stamped)
                self.assertEqual(
                    ['WARNING'], [r.levelname for r in logs.records]
                )


class ResyncVerdictsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock(spec=graph.Graph)
        self.db.execute.return_value = []
        self.handler = mock.AsyncMock()
        self.resolve = mock.AsyncMock(
            return_value=(self.handler, mock.Mock(), {'access_token': 't'})
        )
        self.known = mock.AsyncMock(return_value={})
        self.record = mock.AsyncMock(return_value=1)
        for target, replacement in (
            (
                'imbi.api.endpoints.project_deployments'
                '.resolve_deployment_capability',
                self.resolve,
            ),
            (
                'imbi.api.endpoints.project_deployments.resolve_drift_blocker',
                mock.AsyncMock(),
            ),
            (
                'imbi.api.endpoints._helpers.lookup_project_organization_id',
                mock.AsyncMock(return_value='org-1'),
            ),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        for attr, replacement in (
            ('known_verdicts', self.known),
            ('record_verdicts', self.record),
        ):
            patcher = mock.patch.object(drift, attr, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {FULL_SHA: '{"drift_detected": true}'}, True
        )

    def _marked(self) -> bool:
        return any(
            'drift_verdicts_at' in str(call.args[0])
            and 'SET' in str(call.args[0])
            for call in self.db.execute.await_args_list
        )

    def _release_rows(
        self, committish: str = 'abc1234'
    ) -> list[dict[str, typing.Any]]:
        return [
            {
                'id': '"rel-1"',
                'tag': '"v1.0.0"',
                'committish': f'"{committish}"',
            }
        ]

    async def test_answered_commits_are_not_read_again(self) -> None:
        # The cost that matters is one request per note body, so a
        # project whose verdicts are already stored must pay nothing but
        # the enumeration.
        self.known.return_value = {FULL_SHA: True}
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {}, True
        )
        self.record.return_value = 0
        self.db.execute.side_effect = [
            self._release_rows(),
            [{'id': '"rel-1"'}],
            [{'id': '"p1"'}],
        ]
        result = await drift.resync_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        assert result is not None
        self.assertEqual(0, result.recorded)
        # The stored verdict still answers the release: nothing was read
        # this run, and the release was unanswered until now.
        self.assertEqual(1, result.stamped)
        self.assertEqual(
            [FULL_SHA],
            self.handler.list_commit_notes.await_args.kwargs['skip_shas'],
        )

    async def test_an_unavailable_store_reads_every_note(self) -> None:
        # Skipping on a failed verdict read would report the ref as
        # ingested while ingesting nothing.
        self.known.return_value = None
        await drift.resync_verdicts(self.db, org_slug='org', project_id='p1')
        self.assertEqual(
            [], self.handler.list_commit_notes.await_args.kwargs['skip_shas']
        )

    async def test_records_and_stamps_a_new_note(self) -> None:
        self.db.execute.side_effect = [
            self._release_rows(),
            [{'id': '"rel-1"'}],
            [{'id': '"p1"'}],
        ]
        result = await drift.resync_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        assert result is not None
        self.assertEqual(drift.ResyncResult(recorded=1, stamped=1), result)
        self.assertTrue(self._marked())
        # The verdict reached the release, not just ClickHouse.
        self.assertIs(
            True, self.db.execute.await_args_list[1].args[1]['value']
        )

    async def test_an_incomplete_listing_is_not_marked(self) -> None:
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {FULL_SHA: '{"drift_detected": false}'}, False
        )
        await drift.resync_verdicts(self.db, org_slug='org', project_id='p1')
        self.assertFalse(self._marked())

    async def test_an_ambiguous_committish_is_left_for_the_sweep(self) -> None:
        # Two notes sharing the release's seven-character committish:
        # stamping either would be a guess.
        self.known.return_value = {FULL_SHA: True, 'abc1234' + 'e' * 33: False}
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {}, True
        )
        self.record.return_value = 0
        self.db.execute.side_effect = [
            self._release_rows(),
            [{'id': '"p1"'}],
        ]
        with self.assertLogs(drift.LOGGER, level='WARNING'):
            result = await drift.resync_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        assert result is not None
        self.assertEqual(0, result.stamped)

    async def test_a_verdict_that_landed_mid_read_is_left_alone(
        self,
    ) -> None:
        # The skip set was taken before the enumeration, so a webhook's
        # verdict written during it is not in ``skip_shas``.  Re-writing
        # it from the older tip would carry a newer ``recorded_at`` and
        # beat the fresher row.
        self.known.side_effect = [{}, {FULL_SHA: False}]
        self.db.execute.side_effect = [
            self._release_rows(),
            [{'id': '"rel-1"'}],
            [{'id': '"p1"'}],
        ]
        with self.assertLogs(drift.LOGGER, level='INFO'):
            result = await drift.resync_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        assert result is not None
        self.assertEqual({}, self.record.await_args.args[1])
        # The landed verdict still answers the release.
        self.assertEqual(1, result.stamped)

    async def test_the_backfill_marker_is_written_last(self) -> None:
        # The marker is what stops ``backfill_verdicts`` ever reading
        # this ref again, so it must not land while a later step of this
        # pass can still fail.
        self.db.execute.side_effect = [
            self._release_rows(),
            [{'id': '"rel-1"'}],
            [{'id': '"p1"'}],
        ]
        await drift.resync_verdicts(self.db, org_slug='org', project_id='p1')
        queries = [
            str(call.args[0]) for call in self.db.execute.await_args_list
        ]
        self.assertIn('drift_verdicts_at', queries[-1])

    async def test_a_longer_committish_is_not_truncated(self) -> None:
        # A committish longer than the seven-character bucket must match
        # the note's full SHA, not just the bucket.
        self.known.return_value = {FULL_SHA: True}
        self.handler.list_commit_notes.return_value = base.NotesListing(
            {}, True
        )
        self.record.return_value = 0
        self.db.execute.side_effect = [
            self._release_rows('abc1234ffff9999'),
            [{'id': '"p1"'}],
        ]
        result = await drift.resync_verdicts(
            self.db, org_slug='org', project_id='p1'
        )
        assert result is not None
        self.assertEqual(0, result.stamped)

    async def test_a_failed_write_raises(self) -> None:
        self.record.return_value = None
        with self.assertRaises(RuntimeError):
            await drift.resync_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        self.assertFalse(self._marked())

    async def test_nothing_can_answer_is_none(self) -> None:
        for status_code in (400, 404):
            self.resolve.side_effect = fastapi.HTTPException(
                status_code=status_code, detail='nope'
            )
            self.assertIsNone(
                await drift.resync_verdicts(
                    self.db, org_slug='org', project_id='p1'
                )
            )
        self.resolve.side_effect = None
        self.handler.list_commit_notes.side_effect = NotImplementedError
        self.assertIsNone(
            await drift.resync_verdicts(
                self.db, org_slug='org', project_id='p1'
            )
        )
