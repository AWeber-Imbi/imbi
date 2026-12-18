"""Tests for the workflow run log in ClickHouse (ADR 0021, Run history).

These write through the real code and read the rows back from the live
ClickHouse that ``root:services`` boots.
:func:`apps.api.tests.support.sink_to_clickhouse` puts each publish
straight into its table, as the Iggy sink would.
"""

import datetime
import typing
import uuid
from unittest import mock

from psycopg.types import json as pg_json

from apps.api.tests import support
from apps.api.tests.endpoints import test_workflow_runs
from imbi.api.auth import permissions
from imbi.api.endpoints import workflow_runs
from imbi.api.workflows import sweeper
from imbi.common import clickhouse, iggy
from imbi.common.clickhouse import client
from imbi.common.workflows import history, runtime


class RunHistoryTestCase(test_workflow_runs.WorkflowRunTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The ClickHouse client binds to the loop that opened it, and each
        # test has its own loop, so each test takes its own client.
        previous = client.Clickhouse._instance
        client.Clickhouse._instance = None

        async def restore() -> None:
            await clickhouse.aclose()
            client.Clickhouse._instance = previous

        self.addAsyncCleanup(restore)
        await clickhouse.initialize()
        await clickhouse.setup_schema()

    async def _start(self, url: str) -> str:
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1.2.3'}}
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()['id']

    async def _close(self, run_id: str, status: str) -> None:
        """Do what the engine does to start the trigger and close a run."""
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, port, started_at,'
                " finished_at) VALUES (%s, 'start', 'start', 'manual',"
                " 'Start', 'succeeded', 0, NOW(), NOW())",
                (run_id,),
            )
            cur = await conn.execute(
                "SELECT to_jsonb(s) - ARRAY['run_id', 'state',"
                " 'call_started_at'] FROM workflow_runtime.step_runs AS s"
                ' WHERE run_id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
            assert row is not None
            await runtime.append_event(
                conn, uuid.UUID(run_id), 'step.succeeded', row[0]
            )
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s,'
                ' started_at = NOW(), closed_at = NOW() WHERE id = %s',
                (status, run_id),
            )
            await runtime.append_event(
                conn, uuid.UUID(run_id), 'run.closed', {'status': status}
            )


class SweepTestCase(RunHistoryTestCase):
    async def test_sweep_republishes_then_archives(self) -> None:
        url = await self._workflow()
        # Every publish is lost: the sweep is what fills ClickHouse.
        with mock.patch.object(
            iggy, 'publish_rows', side_effect=iggy.PublishError('down')
        ):
            run_id = await self._start(url)
        await self._close(run_id, 'succeeded')
        before = (await self.client.get(f'{url}/runs/{run_id}')).json()
        self.assertEqual([s['status'] for s in before['steps']], ['succeeded'])

        event_counts = history.event_counts

        async def other_orgs_fail(
            organization_id: str, run_ids: list[str]
        ) -> dict[str, tuple[int, int, int]]:
            if organization_id != self.org:
                raise RuntimeError('ClickHouse refused this batch')
            return await event_counts(organization_id, run_ids)

        # One run per page, and every other organization fails: this
        # run is still swept.
        with (
            support.sink_to_clickhouse(),
            mock.patch.object(sweeper, '_try_sweep_lock', return_value=True),
            mock.patch.object(sweeper, 'PAGE_SIZE', 1),
            mock.patch.object(
                history, 'event_counts', side_effect=other_orgs_fail
            ),
        ):
            # The sweep covers every run in the database, so check this
            # run, not the round's counts.
            await sweeper.sweep_once(self.runs)
            first = (await self.client.get(f'{url}/runs/{run_id}')).json()
            self.assertIsNone(first['log_archived_at'])
            await sweeper.sweep_once(self.runs)

        after = (await self.client.get(f'{url}/runs/{run_id}')).json()
        self.assertIsNotNone(after['log_archived_at'])
        self.assertEqual(after['status'], 'succeeded')
        self.assertEqual(after['steps'], before['steps'])
        async with self.pool.connection() as conn:
            for table in ('run_events', 'step_runs'):
                cur = await conn.execute(
                    f'SELECT COUNT(*) FROM workflow_runtime.{table}'
                    ' WHERE run_id = %s',
                    (run_id,),
                )
                self.assertEqual(await cur.fetchone(), (0,), table)

        workflows = (await self.client.get(self.base + '/')).json()
        self.assertEqual(workflows[0]['runs_30d'], 1)
        self.assertEqual(workflows[0]['last_run_status'], 'succeeded')

    async def test_open_run_is_not_archived(self) -> None:
        url = await self._workflow()
        with support.sink_to_clickhouse():
            run_id = await self._start(url)
        with (
            support.sink_to_clickhouse(),
            mock.patch.object(sweeper, '_try_sweep_lock', return_value=True),
        ):
            await sweeper.sweep_once(self.runs)
            await sweeper.sweep_once(self.runs)
        run = (await self.client.get(f'{url}/runs/{run_id}')).json()
        self.assertIsNone(run['log_archived_at'])


class SummaryTestCase(RunHistoryTestCase):
    async def test_latest_row_wins_over_unmerged_parts(self) -> None:
        """The two-row pattern: reads take the latest row per run."""
        command = client.Clickhouse.get_instance().command
        await command('SYSTEM STOP MERGES imbi.workflow_runs')
        self.addAsyncCleanup(command, 'SYSTEM START MERGES imbi.workflow_runs')
        workflow_id = str(uuid.uuid4())
        now = datetime.datetime.now(datetime.UTC)
        run = {
            'id': uuid.uuid4(),
            'organization_id': self.org,
            'workflow_id': workflow_id,
            'version': 1,
            'origin_kind': 'human',
            'origin_id': self.email,
            'status': 'running',
            'error': None,
            'created_at': now,
            'started_at': now,
            'closed_at': None,
            'last_seq': 2,
        }
        with support.sink_to_clickhouse():
            # Two inserts are two parts, so the rows are not merged.
            await history.publish(run, [], summary=True)
            await history.publish(
                {**run, 'status': 'failed', 'closed_at': now, 'last_seq': 7},
                [],
                summary=True,
            )
        raw = await clickhouse.query(
            'SELECT count() AS rows FROM imbi.workflow_runs'
            ' WHERE organization_id = {org:String}',
            {'org': self.org},
        )
        self.assertEqual(raw[0]['rows'], 2)
        stats = await history.stats(self.org)
        self.assertEqual(stats[workflow_id]['runs_30d'], 1)
        self.assertEqual(stats[workflow_id]['last_status'], 'failed')
        self.assertEqual(
            await history.summaries(self.org, [str(run['id'])]),
            {str(run['id']): 'failed'},
        )

    async def test_skipped_runs_are_left_out_of_stats(self) -> None:
        workflow_id = str(uuid.uuid4())
        now = datetime.datetime.now(datetime.UTC)
        base = {
            'organization_id': self.org,
            'workflow_id': workflow_id,
            'version': 1,
            'origin_kind': 'webhook',
            'origin_id': 'wh-1',
            'error': None,
            'last_seq': 2,
        }
        failed = {
            **base,
            'id': uuid.uuid4(),
            'status': 'failed',
            'created_at': now - datetime.timedelta(minutes=5),
            'started_at': now - datetime.timedelta(minutes=5),
            'closed_at': now - datetime.timedelta(minutes=4),
        }
        skipped = {
            **base,
            'id': uuid.uuid4(),
            'status': 'skipped',
            'created_at': now,
            'started_at': None,
            'closed_at': now,
        }
        only_skipped = {**skipped, 'id': uuid.uuid4()}
        only_skipped['workflow_id'] = str(uuid.uuid4())
        with support.sink_to_clickhouse():
            for run in (failed, skipped, only_skipped):
                await history.publish(run, [], summary=True)
        stats = await history.stats(self.org)
        self.assertEqual(stats[workflow_id]['runs_30d'], 1)
        self.assertEqual(stats[workflow_id]['last_status'], 'failed')
        self.assertEqual(
            stats[workflow_id]['last_run_at'], failed['created_at']
        )
        self.assertNotIn(only_skipped['workflow_id'], stats)


class AttentionTestCase(test_workflow_runs.WorkflowRunTestCase):
    async def test_failed_and_stuck_runs(self) -> None:
        url = await self._workflow()
        ids = []
        for _ in range(3):
            response = await self.client.post(
                f'{url}/runs', json={'inputs': {'version': '1'}}
            )
            ids.append(response.json()['id'])
        failed, stuck, fresh = ids
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                " error = 'timeout', closed_at = NOW() WHERE id = %s",
                (failed,),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running',"
                " due_at = NOW() - INTERVAL '10 minutes' WHERE id = %s",
                (stuck,),
            )
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/attention'
        )
        self.assertEqual(response.status_code, 200, response.text)
        found = {r['id']: r for r in response.json()}
        self.assertEqual(set(found), {failed, stuck})
        self.assertNotIn(fresh, found)
        self.assertEqual(found[failed]['reason'], 'failed')
        self.assertEqual(found[failed]['error'], 'timeout')
        self.assertEqual(found[stuck]['reason'], 'stuck')
        self.assertEqual(found[stuck]['workflow_slug'], 'deploy-guard')
        # No step failed, so the run has no failed step.
        self.assertIsNone(found[failed]['failure'])
        self.assertIsNone(found[stuck]['failure'])

    async def test_expired_lease_of_a_closed_run_is_not_stuck(self) -> None:
        url = await self._workflow()
        ids = []
        for _ in range(2):
            response = await self.client.post(
                f'{url}/runs', json={'inputs': {'version': '1'}}
            )
            ids.append(response.json()['id'])
        closed, open_ = ids
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'succeeded',"
                ' closed_at = NOW() WHERE id = %s',
                (closed,),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running'"
                ' WHERE id = %s',
                (open_,),
            )
            for run_id in ids:
                await conn.execute(
                    'INSERT INTO workflow_runtime.leases'
                    ' (run_id, worker_id, expires_at)'
                    " VALUES (%s, 'gone', NOW() - INTERVAL '1 minute')"
                    ' ON CONFLICT (run_id) DO UPDATE SET'
                    ' worker_id = EXCLUDED.worker_id,'
                    ' expires_at = EXCLUDED.expires_at',
                    (run_id,),
                )
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/attention'
        )
        self.assertEqual(response.status_code, 200, response.text)
        found = {r['id']: r['reason'] for r in response.json()}
        self.assertEqual(found, {open_: 'stuck'})


class OrgRunsTestCase(RunHistoryTestCase):
    OUTPUT: typing.ClassVar[dict[str, typing.Any]] = {
        'task_id': 'T-7',
        'outcome': 'failed_external',
        'reason': 'logzio_api_unauthorized',
        'summary': 'Logz.io refused every request.',
        'result': None,
    }

    async def _fail(
        self, run_id: str, *, held: bool = True, stored: bool = False
    ) -> None:
        """Do what the engine does when an agent step fails a run.

        ``held=False`` closes it before the hold of a failed run
        (``FAILED_RUN_HOLD``), so the sweep can archive it.
        ``stored=False`` leaves ``failed_step`` empty, as for a run that
        an engine before that column closed.
        """
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, port, output,'
                ' started_at, finished_at) VALUES (%s, %s, %s, %s, %s,'
                " 'failed', 1, %s, NOW(), NOW())",
                (
                    run_id,
                    'review',
                    'review',
                    'agent',
                    'Review',
                    pg_json.Jsonb(self.OUTPUT),
                ),
            )
            cur = await conn.execute(
                "SELECT to_jsonb(s) - ARRAY['run_id', 'state',"
                " 'call_started_at'] FROM workflow_runtime.step_runs AS s"
                ' WHERE run_id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
            assert row is not None
            await runtime.append_event(
                conn, uuid.UUID(run_id), 'step.failed', row[0]
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                ' started_at = NOW(), closed_at = NOW() - %s::interval'
                ' WHERE id = %s',
                ('0' if held else '8 days', run_id),
            )
            if stored:
                await runtime.store_failed_step(conn, uuid.UUID(run_id))
            await runtime.append_event(
                conn, uuid.UUID(run_id), 'run.closed', {'status': 'failed'}
            )

    async def _list(self) -> dict[str, dict[str, typing.Any]]:
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/'
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {r['id']: r for r in response.json()}

    async def test_failed_step_of_live_and_archived_runs(self) -> None:
        url = await self._workflow()
        with support.sink_to_clickhouse():
            live, archived, ok = [await self._start(url) for _ in range(3)]
            await self._fail(archived, held=False)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
            await self._fail(live)
            await self._close(ok, 'succeeded')

        found = await self._list()
        self.assertIsNotNone(found[archived]['log_archived_at'])
        self.assertIsNone(found[live]['log_archived_at'])
        self.assertIsNone(found[ok]['failure'])
        for run_id in (live, archived):
            failure = found[run_id]['failure']
            self.assertEqual(failure['node_key'], 'review', run_id)
            self.assertEqual(failure['task_id'], 'T-7')
            self.assertEqual(failure['outcome'], 'failed_external')
            # The caller cannot read agent tasks.
            self.assertIsNone(failure['reason'])
            self.assertIsNone(failure['summary'])
            self.assertEqual(found[run_id]['workflow_slug'], 'deploy-guard')
            self.assertFalse(found[run_id]['stuck'])
            # #1336: the server gives the reason, as in the counts.
            self.assertEqual(found[run_id]['reason'], 'failed')
        self.assertIsNone(found[ok]['reason'])

    async def test_stored_failed_step_needs_no_step_reads(self) -> None:
        """#1336: a run with ``failed_step`` takes its failure from the
        run row, also when archived: no step row or ClickHouse read."""
        url = await self._workflow()
        with support.sink_to_clickhouse():
            live, archived = [await self._start(url) for _ in range(2)]
            await self._fail(archived, held=False, stored=True)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
            await self._fail(live, stored=True)

        with (
            mock.patch.object(history, 'archived_failed_steps') as from_ch,
            mock.patch.object(self.runs, 'failed_steps') as from_pg,
        ):
            found = await self._list()
            response = await self.client.get(
                f'/organizations/{self.org}/workflow-runs/counts'
            )
        from_ch.assert_not_called()
        from_pg.assert_not_called()
        self.assertIsNotNone(found[archived]['log_archived_at'])
        for run_id in (live, archived):
            failure = found[run_id]['failure']
            self.assertEqual(failure['node_key'], 'review', run_id)
            self.assertEqual(failure['title'], 'Review')
            self.assertEqual(failure['task_id'], 'T-7')
            self.assertEqual(failure['outcome'], 'failed_external')
            self.assertIsNone(failure['reason'])
        self.assertEqual(response.status_code, 200, response.text)
        [count] = response.json()
        self.assertEqual(
            (count['count'], count['title'], count['outcome']),
            (2, 'Review', 'failed_external'),
        )

    async def test_archive_stores_the_failed_step(self) -> None:
        """#1336: the archive keeps the failed step of a run closed
        before ``failed_step`` on the run. A run archived before that
        still reads it from ClickHouse."""
        url = await self._workflow()
        with support.sink_to_clickhouse():
            run_id = await self._start(url)
            await self._fail(run_id, held=False)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)

        async def stored() -> typing.Any:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    'SELECT failed_step FROM workflow_runtime.runs'
                    ' WHERE id = %s',
                    (run_id,),
                )
                row = await cur.fetchone()
            assert row is not None
            return row[0]

        self.assertEqual((await stored())['node_key'], 'review')
        with mock.patch.object(
            history,
            'archived_failed_steps',
            wraps=history.archived_failed_steps,
        ) as from_ch:
            self.assertEqual(
                (await self._list())[run_id]['failure']['title'], 'Review'
            )
            from_ch.assert_not_called()
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE workflow_runtime.runs SET failed_step = NULL'
                    ' WHERE id = %s',
                    (run_id,),
                )
            self.assertEqual(
                (await self._list())[run_id]['failure']['title'], 'Review'
            )
            response = await self.client.get(
                f'/organizations/{self.org}/workflow-runs/counts'
            )
            self.assertEqual(from_ch.call_count, 2)
        [count] = response.json()
        self.assertEqual(count['title'], 'Review')

    async def test_attention_run_has_the_failed_step(self) -> None:
        url = await self._workflow()
        run_id = await self._start(url)
        await self._fail(run_id)
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/attention'
        )
        self.assertEqual(response.status_code, 200, response.text)
        found = {r['id']: r for r in response.json()}
        failure = found[run_id]['failure']
        self.assertEqual(failure['node_key'], 'review')
        self.assertEqual(failure['title'], 'Review')

    async def test_retried_step_is_not_the_failure(self) -> None:
        """A step that failed, was retried, and succeeded is not the
        failure of a run that times out after it, also when archived."""

        async def fail_retry_time_out(run_id: str) -> None:
            await self._fail(run_id)
            async with self.pool.connection() as conn, conn.transaction():
                cur = await conn.execute(
                    'UPDATE workflow_runtime.step_runs SET status ='
                    " 'succeeded', finished_at = NOW() WHERE run_id = %s"
                    " RETURNING to_jsonb(step_runs) - ARRAY['run_id',"
                    " 'state', 'call_started_at']",
                    (run_id,),
                )
                row = await cur.fetchone()
                assert row is not None
                await runtime.append_event(
                    conn, uuid.UUID(run_id), 'step.succeeded', row[0]
                )
                await conn.execute(
                    "UPDATE workflow_runtime.runs SET status = 'timed_out',"
                    ' closed_at = NOW() WHERE id = %s',
                    (run_id,),
                )
                await runtime.append_event(
                    conn,
                    uuid.UUID(run_id),
                    'run.closed',
                    {'status': 'timed_out'},
                )

        url = await self._workflow()
        with support.sink_to_clickhouse():
            live, archived = [await self._start(url) for _ in range(2)]
            await fail_retry_time_out(archived)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
            await fail_retry_time_out(live)

        found = await self._list()
        self.assertIsNotNone(found[archived]['log_archived_at'])
        self.assertIsNone(found[live]['log_archived_at'])
        for run_id in (live, archived):
            self.assertIsNone(found[run_id]['failure'], run_id)

    async def test_queued_run_without_lease_is_not_stuck(self) -> None:
        url = await self._workflow()
        run_id = await self._start(url)
        self.assertIs((await self._list())[run_id]['stuck'], False)

    async def test_agent_task_readers_get_the_reason(self) -> None:
        url = await self._workflow()
        run_id = await self._start(url)
        await self._fail(run_id)
        overrides = self.test_app.dependency_overrides
        user_auth = overrides[permissions.get_current_user]

        async def reader() -> permissions.AuthContext:
            auth = await user_auth()
            # A run list hides error text without memory:read.
            auth.permissions.update({'ticket:read', 'memory:read'})
            return auth

        overrides[permissions.get_current_user] = reader
        self.addCleanup(
            overrides.__setitem__, permissions.get_current_user, user_auth
        )
        failure = (await self._list())[run_id]['failure']
        self.assertEqual(failure['reason'], 'logzio_api_unauthorized')
        self.assertEqual(failure['summary'], 'Logz.io refused every request.')

    async def test_agent_task_readers_get_the_full_errors(self) -> None:
        quoted = "invalid_params: 'Secret title' is not a channel"
        url = await self._workflow()
        run_id = await self._start(url)
        await self._fail(run_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET error = %s WHERE id = %s',
                (quoted, run_id),
            )
            await conn.execute(
                'UPDATE workflow_runtime.step_runs SET error = %s'
                ' WHERE run_id = %s',
                (quoted, run_id),
            )

        async def errors() -> list[str]:
            row = (await self._list())[run_id]
            return [row['error'], row['failure']['error']]

        self.assertEqual(await errors(), ['invalid_params'] * 2)
        overrides = self.test_app.dependency_overrides
        user_auth = overrides[permissions.get_current_user]

        async def reader() -> permissions.AuthContext:
            auth = await user_auth()
            # A run list hides error text without memory:read.
            auth.permissions.update({'ticket:read', 'memory:read'})
            return auth

        overrides[permissions.get_current_user] = reader
        self.addCleanup(
            overrides.__setitem__, permissions.get_current_user, user_auth
        )
        self.assertEqual(await errors(), [quoted] * 2)

    async def test_run_archived_during_get_run_is_redacted(self) -> None:
        """When the archive commits between the run read and the step
        read, the run detail uses the archived steps and hides the
        error from a caller who cannot read agent tasks."""
        quoted = "invalid_params: 'Secret title' is not a channel"
        url = await self._workflow()
        with support.sink_to_clickhouse():
            run_id = await self._start(url)
            await self._fail(run_id, held=False)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET error = %s WHERE id = %s',
                (quoted, run_id),
            )
        read_run = workflow_runs._run
        calls = 0

        async def stale_first_read(
            *args: typing.Any, **kwargs: typing.Any
        ) -> dict[str, typing.Any]:
            nonlocal calls
            calls += 1
            row = await read_run(*args, **kwargs)
            # The first read sees the run before the archive commits.
            return {**row, 'log_archived_at': None} if calls == 1 else row

        with mock.patch.object(workflow_runs, '_run', stale_first_read):
            response = await self.client.get(f'{url}/runs/{run_id}')
        self.assertEqual(response.status_code, 200, response.text)
        run = response.json()
        self.assertIsNotNone(run['log_archived_at'])
        self.assertEqual(run['error'], 'invalid_params')
        self.assertEqual([s['node_key'] for s in run['steps']], ['review'])
        self.assertIsNone(run['steps'][0]['output'])

    async def test_get_run_keeps_first_row_when_not_archived(self) -> None:
        """When get_run finds no steps and the run is still not
        archived, it returns the first run row. A later row can carry
        an error from a step that the step read did not see."""
        url = await self._workflow()
        run_id = await self._start(url)
        await self._fail(run_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET error = %s WHERE id = %s',
                ("invalid_params: 'Secret title' is not a channel", run_id),
            )
        read_run = workflow_runs._run
        calls = 0

        async def error_after_first_read(
            *args: typing.Any, **kwargs: typing.Any
        ) -> dict[str, typing.Any]:
            nonlocal calls
            calls += 1
            row = await read_run(*args, **kwargs)
            # The first read sees the run before the engine sets the error.
            return {**row, 'error': None} if calls == 1 else row

        with (
            mock.patch.object(workflow_runs, '_run', error_after_first_read),
            mock.patch.object(
                self.runs, 'steps', mock.AsyncMock(return_value=[])
            ),
        ):
            response = await self.client.get(f'{url}/runs/{run_id}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls, 2)
        run = response.json()
        self.assertIsNone(run['log_archived_at'])
        self.assertIsNone(run['error'])
        self.assertEqual(run['steps'], [])

    async def test_stuck_run_is_flagged(self) -> None:
        url = await self._workflow()
        run_id = await self._start(url)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running',"
                " due_at = NOW() - INTERVAL '10 minutes',"
                " created_at = NOW() - INTERVAL '30 days' WHERE id = %s",
                (run_id,),
            )
        self.assertTrue((await self._list())[run_id]['stuck'])

    async def test_limit_does_not_drop_old_stuck_run(self) -> None:
        url = await self._workflow()
        stuck, fresh = [await self._start(url) for _ in range(2)]
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running',"
                " due_at = NOW() - INTERVAL '10 minutes',"
                " created_at = NOW() - INTERVAL '30 days' WHERE id = %s",
                (stuck,),
            )
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/', params={'limit': 1}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r['id'] for r in response.json()], [fresh, stuck])

    async def test_workflow_filter(self) -> None:
        """#1336: ``workflow`` limits the list and the counts to the
        runs of one workflow, stuck runs too."""
        mine = await self._start(await self._workflow())
        other = await self._start(await self._workflow(name='Other'))
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running',"
                " due_at = NOW() - INTERVAL '10 minutes' WHERE id = %s",
                (other,),
            )
        base = f'/organizations/{self.org}/workflow-runs'
        for params, expected in (
            ({}, {mine, other}),
            ({'workflow': 'deploy-guard'}, {mine}),
            ({'workflow': 'other'}, {other}),
            ({'workflow': 'missing'}, set()),
        ):
            listed = await self.client.get(f'{base}/', params=params)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual({r['id'] for r in listed.json()}, expected)
            counts = await self.client.get(f'{base}/counts', params=params)
            self.assertEqual(counts.status_code, 200, counts.text)
            self.assertEqual(
                sum(c['count'] for c in counts.json()), len(expected)
            )

    async def test_counts_have_no_limit(self) -> None:
        """#769: the counts take every run, also past the list limit."""
        url = await self._workflow()
        with support.sink_to_clickhouse():
            archived, *failed, ok = [await self._start(url) for _ in range(4)]
            await self._fail(archived, held=False)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
            for run_id in failed:
                await self._fail(run_id)
            await self._close(ok, 'succeeded')
        listed = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/', params={'limit': 1}
        )
        self.assertEqual(len(listed.json()), 1)

        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/counts'
        )
        self.assertEqual(response.status_code, 200, response.text)
        found = sorted(response.json(), key=lambda c: c['status'])
        for count in found:
            self.assertEqual(count['workflow_slug'], 'deploy-guard')
            self.assertFalse(count['stuck'])
        self.assertEqual(
            [
                (c['status'], c['count'], c['reason'], c['title'])
                for c in found
            ],
            [
                # Live and archived runs alike. No task reason for this
                # caller, and no errors.
                ('failed', 3, 'failed', 'Review'),
                ('succeeded', 1, None, None),
            ],
        )

    async def test_counts_give_task_readers_the_reason(self) -> None:
        url = await self._workflow()
        await self._fail(await self._start(url))
        overrides = self.test_app.dependency_overrides
        user_auth = overrides[permissions.get_current_user]

        async def reader() -> permissions.AuthContext:
            auth = await user_auth()
            # A run list hides error text without memory:read.
            auth.permissions.update({'ticket:read', 'memory:read'})
            return auth

        overrides[permissions.get_current_user] = reader
        self.addCleanup(
            overrides.__setitem__, permissions.get_current_user, user_auth
        )
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/counts'
        )
        self.assertEqual(response.status_code, 200, response.text)
        [count] = response.json()
        self.assertEqual(count['reason'], 'logzio_api_unauthorized')
        self.assertEqual(count['outcome'], 'failed_external')
        # #1336: the list and the run give the same reason.
        [listed] = (await self._list()).values()
        self.assertEqual(listed['reason'], 'logzio_api_unauthorized')
        detail = await self.client.get(f'{url}/runs/{listed["id"]}')
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()['reason'], 'logzio_api_unauthorized')

    async def test_detail_reason_is_the_error_code(self) -> None:
        """For a caller who cannot read agent tasks, the run detail of a
        run without task content gives the error code as its reason, as
        the list and the counts do. Its steps keep the full error."""
        error = 'request_failed: upstream unavailable'
        url = await self._workflow()
        run_id = await self._start(url)
        await self._fail(run_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET error = %s WHERE id = %s',
                (error, run_id),
            )
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET node_type = 'http',"
                ' error = %s WHERE run_id = %s',
                (error, run_id),
            )
        detail = (await self.client.get(f'{url}/runs/{run_id}')).json()
        self.assertEqual(detail['reason'], 'request_failed')
        self.assertEqual(detail['steps'][-1]['error'], error)

    async def test_counts_search(self) -> None:
        """#1336: ``search`` counts every matching run, not only the
        listed ones, by the fields that the Runs tab searches."""
        url = await self._workflow()
        with support.sink_to_clickhouse():
            archived, live, ok = [await self._start(url) for _ in range(3)]
            await self._fail(archived, held=False)
            with mock.patch.object(
                sweeper, '_try_sweep_lock', return_value=True
            ):
                await sweeper.sweep_once(self.runs)
                await sweeper.sweep_once(self.runs)
            await self._fail(live, stored=True)
            await self._close(ok, 'succeeded')
        other = await self._start(await self._workflow(name='Other'))
        for search, expected in (
            ('', 4),
            ('t-7', 2),  # the task id, also of the archived run
            (' REVIEW ', 2),  # the failed step title
            (ok[:8], 1),
            (other, 1),
            ('Other', 1),
            ('no-such-run', 0),
        ):
            response = await self.client.get(
                f'/organizations/{self.org}/workflow-runs/counts',
                params={'search': search},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                sum(c['count'] for c in response.json()), expected, search
            )

    async def test_new_stuck_run_does_not_use_the_limit(self) -> None:
        url = await self._workflow()
        failed, stuck = [await self._start(url) for _ in range(2)]
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'failed',"
                ' closed_at = NOW(),'
                " created_at = NOW() - INTERVAL '1 day' WHERE id = %s",
                (failed,),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'running',"
                " due_at = NOW() - INTERVAL '10 minutes' WHERE id = %s",
                (stuck,),
            )
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-runs/', params={'limit': 1}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r['id'] for r in response.json()], [stuck, failed])
