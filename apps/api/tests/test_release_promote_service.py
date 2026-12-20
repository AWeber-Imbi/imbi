"""Tests for the release-promote watcher (poll loop, status, outcomes)."""

from __future__ import annotations

import asyncio
import json
import typing
import unittest
from unittest import mock

import dotenv
import fastapi

from imbi.api.endpoints import project_deployments
from imbi.api.release_promote import queue, service
from imbi.common import graph
from imbi.common.plugins import base as plugin_base


def _job(**overrides: typing.Any) -> service.WatchJob:
    fields: dict[str, typing.Any] = {
        'org_slug': 'octo',
        'project_id': 'p1',
        'release_id': 'rel1',
        'tag': '1.2.3',
        'committish': 'abc1234',
        'to_environment': 'staging',
        'from_environment': 'testing',
        'run_id': '4242',
        'run_url': 'https://ghe/run/4242',
        'requested_by': 'daves@aweber.com',
        'deploy': True,
    }
    fields.update(overrides)
    return service.WatchJob(**fields)


def _run(status: str, run_url: str | None = None) -> plugin_base.ArtifactRun:
    return plugin_base.ArtifactRun(
        run_id='4242',
        run_url=run_url,
        status=typing.cast(typing.Any, status),
    )


def _deployment(
    status: str = 'queued', run_id: str = '99'
) -> plugin_base.DeploymentRun:
    return plugin_base.DeploymentRun(
        run_id=run_id,
        run_url='https://ghe/deployments/99',
        status=typing.cast(typing.Any, status),
    )


class _Harness:
    """Patches the endpoint helpers ``run_watch`` delegates to.

    *statuses* drives the build poll; *rollout* drives the rollout poll
    that follows it.  ``complete_promote_build`` hands back a Deployment
    by default, because that is what a deployable promote does.
    """

    def __init__(
        self,
        *statuses: str,
        rollout: tuple[str, ...] = (),
        patch_status: bool = True,
    ) -> None:
        self.patch_status = patch_status
        self.poll = mock.AsyncMock(
            side_effect=[_run(status) for status in statuses]
        )
        self.complete = mock.AsyncMock(return_value=_deployment())
        self.poll_rollout = mock.AsyncMock(
            side_effect=[_deployment(status) for status in rollout]
        )
        # On the live graph the real blocker write runs: it holds the
        # owner check.
        self.fail = (
            mock.AsyncMock(return_value=True)
            if patch_status
            else mock.AsyncMock(wraps=project_deployments.fail_promote_build)
        )
        self.append = mock.AsyncMock(return_value=(mock.Mock(), 'appended'))
        self.complete_opslog = mock.AsyncMock(return_value=True)
        self.set_status = mock.AsyncMock()
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def __enter__(self) -> _Harness:
        self._patches = [
            mock.patch(
                'imbi.api.endpoints.project_deployments.poll_artifact_run',
                self.poll,
            ),
            mock.patch(
                'imbi.api.endpoints.project_deployments.poll_promote_rollout',
                self.poll_rollout,
            ),
            mock.patch(
                'imbi.api.endpoints.project_deployments'
                '.complete_promote_build',
                self.complete,
            ),
            mock.patch(
                'imbi.api.endpoints.project_deployments.fail_promote_build',
                self.fail,
            ),
            mock.patch(
                'imbi.api.endpoints.releases.append_deployment_event',
                self.append,
            ),
            mock.patch(
                'imbi.api.endpoints.operations_log.complete_opslog_entry',
                self.complete_opslog,
            ),
        ]
        if self.patch_status:
            self._patches.append(
                mock.patch.object(service, 'set_status', self.set_status)
            )
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        for patch in reversed(self._patches):
            patch.stop()

    def closed(self) -> list[tuple[str, str | None]]:
        """``(status, note)`` of every deployment close-out written."""
        return [
            (call.kwargs['status'], call.kwargs.get('note'))
            for call in self.append.await_args_list
        ]

    def states(self) -> list[str]:
        return [
            call.kwargs['status'] for call in self.set_status.await_args_list
        ]


class RunWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_completes_and_deploys(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            state = await service.run_watch(
                db, _job(), sleep=harness.sleep, valkey_client='vk'
            )
        self.assertEqual('success', state)
        harness.complete.assert_awaited_once()
        harness.fail.assert_not_awaited()
        kwargs = harness.complete.await_args.kwargs
        self.assertTrue(kwargs['deploy'])
        self.assertEqual('1.2.3', kwargs['tag'])
        self.assertEqual('daves@aweber.com', kwargs['requested_by'])
        self.assertEqual('vk', kwargs['valkey_client'])
        # ``deploying`` spans creating the Deployment *and* waiting on the
        # rollout; ``success`` lands only once that rollout is green.
        self.assertEqual(
            ['deploying', 'deploying', 'success'], harness.states()
        )

    async def test_success_waits_for_the_rollout(self) -> None:
        """``success`` must not land when the Deployment is merely created.

        Regression guard: reporting success at the handover told the UI
        the promote had shipped while the rollout had not yet started,
        which tore down the progress toast and refetched the release
        views before there was anything new to read.
        """
        db = mock.AsyncMock()
        with _Harness(
            'success', rollout=('in_progress', 'success')
        ) as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        self.assertEqual(2, harness.poll_rollout.await_count)
        self.assertEqual(
            '99', harness.poll_rollout.await_args.kwargs['run_id']
        )
        # Still ``deploying`` on every write until the rollout settles.
        self.assertEqual(
            ['deploying', 'deploying', 'deploying', 'success'],
            harness.states(),
        )
        # The run of the deployment, for a promotion of a stage
        # (ADR 0039), once the watcher knows it.
        self.assertEqual(
            ['', '99', '99', '99'],
            [
                call.kwargs['deployment_run_id']
                for call in harness.set_status.await_args_list
            ],
        )

    async def test_releasable_only_skips_the_deploy_phase(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success') as harness:
            # A build-only promote creates no Deployment to watch.
            harness.complete.return_value = None
            state = await service.run_watch(
                db, _job(deploy=False, to_environment=''), sleep=harness.sleep
            )
        self.assertEqual('success', state)
        self.assertFalse(harness.complete.await_args.kwargs['deploy'])
        harness.poll_rollout.assert_not_awaited()
        # Never advertises a deploy phase it isn't going to run.
        self.assertNotIn('deploying', harness.states())

    async def test_deployment_without_a_run_id_settles_immediately(
        self,
    ) -> None:
        """Nothing to poll is not a failure; the Deployment still exists."""
        db = mock.AsyncMock()
        with _Harness('success') as harness:
            harness.complete.return_value = _deployment(run_id='')
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        harness.poll_rollout.assert_not_awaited()

    async def test_polls_until_terminal(self) -> None:
        db = mock.AsyncMock()
        with _Harness(
            'queued', 'in_progress', 'success', rollout=('success',)
        ) as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        self.assertEqual(3, harness.poll.await_count)
        # Build intervals back off and are capped; the trailing sleep is
        # the rollout loop's, which has its own ceiling.
        build_sleeps = harness.slept[:2]
        self.assertEqual(2, len(build_sleeps))
        self.assertLessEqual(build_sleeps[0], build_sleeps[1])
        self.assertLessEqual(max(build_sleeps), service.POLL_MAX_SECONDS)
        self.assertIn('building', harness.states())

    async def test_rollout_backs_off_and_is_capped(self) -> None:
        db = mock.AsyncMock()
        with _Harness(
            'success', rollout=('queued', 'in_progress', 'success')
        ) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        # No build sleeps (one poll, terminal), so every sleep is a
        # rollout sleep.
        self.assertEqual(3, len(harness.slept))
        self.assertEqual(service.DEPLOY_POLL_INITIAL_SECONDS, harness.slept[0])
        self.assertLessEqual(harness.slept[0], harness.slept[1])
        self.assertLessEqual(
            max(harness.slept), service.DEPLOY_POLL_MAX_SECONDS
        )

    async def test_failed_rollout_does_not_block_the_release(self) -> None:
        """A green build with a red rollout leaves the tag shippable."""
        db = mock.AsyncMock()
        with _Harness('success', rollout=('failure',)) as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('deploy_failed', state)
        # ``fail_promote_build`` is what blocks a tag — never called here.
        harness.fail.assert_not_awaited()
        self.assertEqual('deploy_failed', harness.states()[-1])
        error = harness.set_status.await_args_list[-1].kwargs['error']
        self.assertIn('staging', error)
        self.assertIn('not blocked', error)

    async def test_cancelled_rollout_does_not_block_the_release(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('cancelled',)) as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('deploy_failed', state)
        harness.fail.assert_not_awaited()

    async def test_rollout_timeout_does_not_block_the_release(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('in_progress',)) as harness:
            state = await service.run_watch(
                db,
                _job(),
                sleep=harness.sleep,
                deploy_timeout_seconds=0,
            )
        self.assertEqual('deploy_failed', state)
        harness.fail.assert_not_awaited()
        error = harness.set_status.await_args_list[-1].kwargs['error']
        self.assertIn('did not finish', error)

    async def test_lost_rollout_reports_failed_not_deploying(self) -> None:
        """A poll that blows up must not strand the status on ``deploying``.

        The UI polls until it sees a terminal state, so leaving
        ``deploying`` behind would spin forever against a promote nothing
        is driving.
        """
        db = mock.AsyncMock()
        with _Harness('success') as harness:
            harness.poll_rollout.side_effect = RuntimeError('ghe exploded')
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('failed', state)
        harness.fail.assert_not_awaited()
        self.assertEqual('failed', harness.states()[-1])
        error = harness.set_status.await_args_list[-1].kwargs['error']
        self.assertIn('ghe exploded', error)

    async def test_failed_rollout_status_write_leaves_the_job_pending(
        self,
    ) -> None:
        """A status write that fails in the rollout is raised, not ``failed``.

        The queue acks a normal return.  The error must reach the queue,
        so that the job stays pending and a reclaim retries it.
        """
        db = mock.AsyncMock()
        with _Harness('success', rollout=('in_progress',)) as harness:
            harness.set_status.side_effect = [
                True,
                True,
                RuntimeError('graph down'),
                True,
            ]
            with self.assertRaises(service.StatusWriteFailed):
                await service.run_watch(
                    db, _job(requested_at='t1'), sleep=harness.sleep
                )
        self.assertNotIn('failed', harness.states())

    async def test_failed_build_blocks_the_release(self) -> None:
        db = mock.AsyncMock()
        with _Harness('failure') as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('build_failed', state)
        harness.complete.assert_not_awaited()
        harness.fail.assert_awaited_once()
        kwargs = harness.fail.await_args.kwargs
        self.assertEqual('1.2.3', kwargs['tag'])
        self.assertIn('failure', kwargs['reason'])
        self.assertEqual(['build_failed'], harness.states())

    async def test_cancelled_build_blocks_the_release(self) -> None:
        db = mock.AsyncMock()
        with _Harness('cancelled') as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('build_failed', state)
        harness.fail.assert_awaited_once()
        self.assertIn('cancelled', harness.fail.await_args.kwargs['reason'])

    async def test_timeout_blocks_the_release(self) -> None:
        db = mock.AsyncMock()
        with _Harness('in_progress') as harness:
            state = await service.run_watch(
                db,
                _job(),
                sleep=harness.sleep,
                timeout_seconds=0,
            )
        self.assertEqual('build_failed', state)
        harness.complete.assert_not_awaited()
        harness.fail.assert_awaited_once()
        self.assertIn(
            'did not finish', harness.fail.await_args.kwargs['reason']
        )

    async def test_missing_run_id_does_not_block(self) -> None:
        """A dispatch with no run id is unwatchable, not a failed build.

        The build may well be green, so blocking the tag would wedge a
        release that is fine.  Report it and leave the tag shippable.
        """
        db = mock.AsyncMock()
        with _Harness() as harness:
            state = await service.run_watch(
                db, _job(run_id=''), sleep=harness.sleep
            )
        self.assertEqual('failed', state)
        harness.poll.assert_not_awaited()
        harness.fail.assert_not_awaited()
        harness.complete.assert_not_awaited()
        self.assertEqual(['failed'], harness.states())

    async def test_completion_failure_does_not_block(self) -> None:
        """The build succeeded; only Imbi's follow-through broke."""
        db = mock.AsyncMock()
        with _Harness('success') as harness:
            harness.complete.side_effect = RuntimeError('graph exploded')
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('failed', state)
        harness.fail.assert_not_awaited()
        self.assertEqual(['deploying', 'failed'], harness.states())
        error = harness.set_status.await_args_list[-1].kwargs['error']
        self.assertIn('graph exploded', error)

    async def test_release_period_refusal_reports_the_reason(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success') as harness:
            harness.complete.side_effect = fastapi.HTTPException(
                409,
                {
                    'error': 'release_period_blocked',
                    'message': 'Needs admin approval.',
                },
            )
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('failed', state)
        harness.fail.assert_not_awaited()
        self.assertEqual(['deploying', 'failed'], harness.states())
        error = harness.set_status.await_args_list[-1].kwargs['error']
        self.assertIn('refused. Needs admin approval.', error)

    async def test_run_url_from_the_poll_is_carried_forward(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.poll.side_effect = [
                _run('success', run_url='https://ghe/run/late')
            ]
            await service.run_watch(db, _job(run_url=''), sleep=harness.sleep)
        self.assertEqual(
            'https://ghe/run/late',
            harness.complete.await_args.kwargs['run_url'],
        )
        # The rollout phase keeps pointing at the build run rather than
        # swapping in the Deployment's own URL.
        self.assertEqual(
            'https://ghe/run/late',
            harness.set_status.await_args_list[-1].kwargs['artifact_run_url'],
        )


class RolloutCloseOutTests(unittest.IsolatedAsyncioTestCase):
    """The watcher closes the deployment it opened.

    Before this the watcher wrote its answer only to
    ``Project.promote_status``, so a failed rollout left its deployment
    ``in_progress`` forever and a successful one depended on a webhook
    correlating -- the missing close-out that grew the stuck backlog.
    """

    async def test_successful_rollout_is_recorded(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual([('success', 'rollout succeeded')], harness.closed())
        kwargs = harness.append.await_args.kwargs
        self.assertEqual('rel1', kwargs['release_id'])
        self.assertEqual('staging', kwargs['env_slug'])
        # The rollout's own run id, not the build's.
        self.assertEqual('99', kwargs['external_run_id'])
        self.assertEqual('promote-watcher', kwargs['source'])
        # The deployment_recorded workflow trigger sees the close-out.
        self.assertTrue(kwargs['announce'])

    async def test_close_out_keeps_a_recorded_deployer(self) -> None:
        # A resync may have recorded the remote deployer on the adopted
        # node: the upsert gets no deployer, so it cannot overwrite one.
        db = mock.AsyncMock()
        db.execute.return_value = [{'id': 'dep-1'}]
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertIsNone(harness.append.await_args.kwargs['performed_by'])

    async def test_close_out_creating_the_node_names_the_requester(
        self,
    ) -> None:
        # No node yet: the upsert creates it, and its announcement must
        # carry the requester.
        db = mock.AsyncMock()
        db.execute.return_value = []
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual(
            'daves@aweber.com',
            harness.append.await_args.kwargs['performed_by'],
        )

    async def test_close_out_names_the_requester_when_unknown(self) -> None:
        # The fill-only write names the requester where none is set.
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        query, params, _columns = db.execute.await_args.args
        self.assertIn('COALESCE(d.performed_by, {requester})', query)
        self.assertEqual(
            {
                'project_id': 'p1',
                'run_id': '99',
                'requester': 'daves@aweber.com',
            },
            params,
        )

    async def test_close_out_fills_the_deployer_before_the_upsert(
        self,
    ) -> None:
        # The upsert's announcement reads the node's deployer for the
        # deployment_recorded trigger, so the fill must come first.
        db = mock.AsyncMock()
        calls: list[str] = []
        db.execute.side_effect = lambda *_a, **_k: calls.append('fill')
        with _Harness('success', rollout=('success',)) as harness:
            harness.append.side_effect = lambda *_a, **_k: (
                calls.append('append') or (mock.Mock(), 'updated')
            )
            await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual(['fill', 'append', 'fill'], calls)

    async def test_failed_rollout_is_recorded(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('failure',)) as harness:
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('deploy_failed', state)
        self.assertEqual([('failed', 'rollout failure')], harness.closed())

    async def test_rollout_timeout_is_recorded(self) -> None:
        db = mock.AsyncMock()
        with _Harness(
            'success', rollout=('in_progress', 'in_progress')
        ) as harness:
            state = await service.run_watch(
                db,
                _job(),
                sleep=harness.sleep,
                deploy_timeout_seconds=0,
            )
        self.assertEqual('deploy_failed', state)
        status, note = harness.closed()[0]
        self.assertEqual('failed', status)
        assert note is not None
        self.assertIn('did not finish', note)

    async def test_write_failure_does_not_change_the_outcome(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.append.side_effect = RuntimeError('graph down')
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        # Only a write conflict is worth another attempt.
        self.assertEqual(1, harness.append.await_count)

    async def test_write_conflict_is_retried(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.append.side_effect = [
                RuntimeError('Entity failed to be updated: 3'),
                (mock.Mock(), 'updated'),
            ]
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        self.assertEqual(
            [('success', 'rollout succeeded')] * 2, harness.closed()
        )

    async def test_repeated_write_conflicts_give_up(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.append.side_effect = RuntimeError(
                'Entity failed to be updated: 3'
            )
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)
        self.assertEqual(
            service._STATUS_WRITE_RETRIES,  # pyright: ignore[reportPrivateUsage]
            harness.append.await_count,
        )

    async def test_operations_log_entry_is_closed(self) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        harness.complete_opslog.assert_awaited_once()
        run_id, _completed_at, project_id, status = (
            harness.complete_opslog.await_args.args
        )
        self.assertEqual(('99', 'p1', 'success'), (run_id, project_id, status))

    async def test_failed_rollout_closes_the_operations_log_entry(
        self,
    ) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('failure',)) as harness:
            await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('failed', harness.complete_opslog.await_args.args[3])

    async def test_operations_log_is_closed_when_the_graph_write_fails(
        self,
    ) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.append.side_effect = RuntimeError('graph down')
            await service.run_watch(db, _job(), sleep=harness.sleep)
        harness.complete_opslog.assert_awaited_once()

    async def test_operations_log_failure_does_not_change_the_outcome(
        self,
    ) -> None:
        db = mock.AsyncMock()
        with _Harness('success', rollout=('success',)) as harness:
            harness.complete_opslog.side_effect = RuntimeError('ch down')
            state = await service.run_watch(db, _job(), sleep=harness.sleep)
        self.assertEqual('success', state)


class MarkAbandonedTests(unittest.IsolatedAsyncioTestCase):
    """A dead-lettered promote closes the deployment it opened.

    Nothing is going to watch it now, so leaving it in flight would add
    to the stuck backlog the queue's own docstring warns about.
    """

    async def test_closes_the_in_flight_deployment(self) -> None:
        from imbi.api.release_promote import queue

        db = mock.AsyncMock()
        with (
            mock.patch(
                'imbi.common.deployments.close_in_flight',
                mock.AsyncMock(return_value=['dep-1']),
            ) as close,
            mock.patch.object(queue, 'set_status', mock.AsyncMock()),
        ):
            await queue._mark_abandoned(
                db, _job(requested_at='2026-12-04T12:00:00+00:00')
            )
        kwargs = close.await_args.kwargs
        self.assertEqual('rel1', kwargs['release_id'])
        self.assertEqual('staging', kwargs['env_slug'])
        self.assertEqual('failed', kwargs['status'])
        self.assertEqual('promote-queue', kwargs['source'])
        # #1401: bounded to this attempt.
        self.assertEqual('2026-12-04T12:00:00+00:00', kwargs['created_after'])
        self.assertGreater(kwargs['created_before'], kwargs['created_after'])

    async def test_a_close_failure_still_reports_the_status(self) -> None:
        from imbi.api.release_promote import queue

        db = mock.AsyncMock()
        with (
            mock.patch(
                'imbi.common.deployments.close_in_flight',
                mock.AsyncMock(side_effect=RuntimeError('graph down')),
            ),
            mock.patch.object(
                queue, 'set_status', mock.AsyncMock()
            ) as set_status,
        ):
            await queue._mark_abandoned(db, _job())
        set_status.assert_awaited_once()

    async def test_a_superseded_promote_does_not_close(self) -> None:
        # #1393: a newer promote of the tag owns the status and its
        # deployment.
        from imbi.api.release_promote import queue

        with (
            mock.patch(
                'imbi.common.deployments.close_in_flight', mock.AsyncMock()
            ) as close,
            mock.patch.object(
                queue, 'set_status', mock.AsyncMock(return_value=False)
            ),
        ):
            await queue._mark_abandoned(mock.AsyncMock(), _job())
        close.assert_not_awaited()

    async def test_a_failed_status_write_leaves_the_message_pending(
        self,
    ) -> None:
        # The owner's status write raises after its retries: do not
        # dead-letter or ack, so a reclaim tries the abandonment again.
        from imbi.api.release_promote import queue

        client = mock.AsyncMock()
        fields = {'job': _job().model_dump_json()}
        with (
            mock.patch.object(
                queue.streams,
                'delivery_count',
                mock.AsyncMock(return_value=queue.MAX_DELIVERIES),
            ),
            mock.patch.object(
                queue,
                'set_status',
                mock.AsyncMock(side_effect=RuntimeError('graph down')),
            ),
            self.assertRaises(RuntimeError),
        ):
            await queue._maybe_dead_letter(
                client, mock.AsyncMock(), b'1-0', fields
            )
        client.xadd.assert_not_awaited()
        client.xack.assert_not_awaited()


class ReadStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_project_is_idle(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = []
        status = await service.read_status(db, 'p1')
        self.assertEqual('idle', status.status)

    async def test_unrecognized_status_falls_back_to_idle(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = [{'status': 'wat', 'tag': '1.0.0'}]
        status = await service.read_status(db, 'p1')
        self.assertEqual('idle', status.status)


class SetStatusFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_write_without_owner_is_best_effort(self) -> None:
        db = mock.AsyncMock()
        db.execute.side_effect = RuntimeError('boom')
        self.assertTrue(
            await service.set_status(db, 'p1', status='building', retry=False)
        )

    async def test_failed_write_with_owner_raises(self) -> None:
        """A watcher must not continue when its ownership is not known."""
        db = mock.AsyncMock()
        db.execute.side_effect = RuntimeError('boom')
        with self.assertRaises(RuntimeError):
            await service.set_status(
                db, 'p1', status='success', retry=False, owner='a'
            )


class WatchJobPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_job_queued_before_approved_sha_still_runs(self) -> None:
        """A job already in the stream at deploy time has no approved_sha.

        It parses with an empty value, and ``complete_promote_build``
        then gates the short ``committish`` instead.
        """
        payload = _job().model_dump()
        del payload['approved_sha']
        job = service.WatchJob.model_validate_json(json.dumps(payload))
        self.assertEqual('', job.approved_sha)
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(mock.AsyncMock(), job, sleep=harness.sleep)
        kwargs = harness.complete.await_args.kwargs
        self.assertEqual('', kwargs['approved_sha'])
        self.assertEqual('abc1234', kwargs['committish'])

    async def test_passes_requested_at_to_the_completion(self) -> None:
        # SYN-2: the completion matches its own deployment on it.
        job = _job().model_copy(update={'requested_at': '2026-12-04T12:00'})
        with _Harness('success', rollout=('success',)) as harness:
            await service.run_watch(mock.AsyncMock(), job, sleep=harness.sleep)
        kwargs = harness.complete.await_args.kwargs
        self.assertEqual('2026-12-04T12:00', kwargs['requested_at'])


class ClaimBuildTests(unittest.IsolatedAsyncioTestCase):
    """SYN-8: only one request for a tag claims its build.

    Runs against the live graph: the claim is one Cypher statement.
    """

    _PROJECT = 'test-claim-build-project'
    _ORG = 'test-claim-build-org'

    async def asyncSetUp(self) -> None:
        dotenv.load_dotenv()
        self.graph = graph.Graph()
        await self.graph.open()
        await self._cleanup()
        # The promote writes the Release of the tag before the claim.
        # The Team and Organization let a failed build file its blocker.
        await self.graph.execute(
            'CREATE (o:Organization {{slug: {org}}})'
            '<-[:BELONGS_TO]-(t:Team {{slug: {org}}})'
            '<-[:OWNED_BY]-(p:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(:Release {{tag: '1.0.0'}}) "
            "CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: '1.0.1'}}) "
            'RETURN p.id AS id',
            {'id': self._PROJECT, 'org': self._ORG},
            ['id'],
        )

    async def asyncTearDown(self) -> None:
        await self._cleanup()
        await self.graph.close()

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) '
            'OPTIONAL MATCH (p)-[:HAS_RELEASE]->(r:Release) '
            'OPTIONAL MATCH (r)-[:BLOCKED_BY]->(b:Blocker) '
            'OPTIONAL MATCH (p)-[:OWNED_BY]->(t:Team)'
            '-[:BELONGS_TO]->(o:Organization) '
            'DETACH DELETE p, r, b, t, o RETURN 1 AS ok',
            {'id': self._PROJECT},
            ['ok'],
        )

    def _job(self, **overrides: typing.Any) -> service.WatchJob:
        return _job(project_id=self._PROJECT, org_slug=self._ORG, **overrides)

    async def _blockers(self, tag: str = '1.0.0') -> int:
        """Count the blockers on the ``Release`` of *tag*."""
        rows = await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            '-[:HAS_RELEASE]->(:Release {{tag: {tag}}})'
            '-[:BLOCKED_BY]->(b:Blocker) RETURN count(b) AS n',
            {'id': self._PROJECT, 'tag': tag},
            ['n'],
        )
        return int(graph.parse_agtype(rows[0]['n'])) if rows else 0

    async def _claim(self, tag: str = '1.0.0', owner: str = 'a') -> bool:
        return await service.claim_build(
            self.graph,
            self._PROJECT,
            tag=tag,
            committish='abc1234',
            environment='production',
            from_environment='staging',
            requested_by='alice',
            owner=owner,
        )

    async def test_two_concurrent_claims_have_one_winner(self) -> None:
        results = await asyncio.gather(self._claim(), self._claim())
        self.assertEqual([False, True], sorted(results))
        status = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual('building', status.status)

    async def test_another_tag_is_not_refused(self) -> None:
        self.assertTrue(await self._claim('1.0.0'))
        self.assertTrue(await self._claim('1.0.1'))

    async def test_another_tag_does_not_hide_a_claim(self) -> None:
        # UI-6: the claim of 1.0.1 writes over the Project slot, but the
        # build of 1.0.0 still runs.
        self.assertTrue(await self._claim('1.0.0'))
        self.assertTrue(await self._claim('1.0.1'))
        self.assertFalse(await self._claim('1.0.0'))

    async def test_a_stale_claim_is_taken_over(self) -> None:
        self.assertTrue(await self._claim())
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})-[:HAS_RELEASE]->(r:Release) '
            "SET r.promote_at = '2020-01-01' RETURN r.id AS id",
            {'id': self._PROJECT},
            ['id'],
        )
        self.assertTrue(await self._claim())

    async def test_a_superseded_watcher_does_not_touch_the_new_promote(
        self,
    ) -> None:
        """#1393: a newer promote took over a stale claim.

        The old watcher must not write its status or finish its build.
        """
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) '
            "CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: '1.2.3'}}) "
            'RETURN p.id AS id',
            {'id': self._PROJECT},
            ['id'],
        )
        self.assertTrue(await self._claim('1.2.3', owner='old'))
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})-[:HAS_RELEASE]->(r:Release) '
            "SET r.promote_at = '2020-01-01' RETURN r.id AS id",
            {'id': self._PROJECT},
            ['id'],
        )
        self.assertTrue(await self._claim('1.2.3', owner='new'))
        old = self._job(requested_at='old')
        with _Harness('success', patch_status=False) as harness:
            with self.assertRaises(service.Superseded):
                await service.run_watch(self.graph, old, sleep=harness.sleep)
        harness.complete.assert_not_awaited()
        harness.fail.assert_not_awaited()
        for tag in (None, '1.2.3'):
            status = await service.read_status(self.graph, self._PROJECT, tag)
            self.assertEqual('building', status.status)
            self.assertIsNone(status.artifact_run_id)
        # The owner's own watcher still writes.
        new = self._job(requested_at='new')
        with _Harness('failure', patch_status=False) as harness:
            state = await service.run_watch(
                self.graph, new, sleep=harness.sleep
            )
        self.assertEqual('build_failed', state)
        harness.fail.assert_awaited_once()
        self.assertEqual(1, await self._blockers('1.2.3'))

    async def test_a_superseded_failed_watcher_does_not_write_the_new_promote(
        self,
    ) -> None:
        """#1393: the old build fails after a same-tag takeover.

        The old watcher does not block the tag that the newer promote
        builds, does not write its status, and stops with Superseded.
        """
        self.assertTrue(await self._claim('1.0.0', owner='old'))
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})-[:HAS_RELEASE]->(r:Release) '
            "SET r.promote_at = '2020-01-01' RETURN r.id AS id",
            {'id': self._PROJECT},
            ['id'],
        )
        self.assertTrue(await self._claim('1.0.0', owner='new'))
        old = self._job(tag='1.0.0', requested_at='old')
        with _Harness('failure', patch_status=False) as harness:
            with self.assertRaises(service.Superseded):
                await service.run_watch(self.graph, old, sleep=harness.sleep)
        self.assertEqual(0, await self._blockers())
        for tag in (None, '1.0.0'):
            status = await service.read_status(self.graph, self._PROJECT, tag)
            self.assertEqual('building', status.status)
            self.assertIsNone(status.error)

    async def test_a_takeover_between_the_check_and_the_block_does_not_block(
        self,
    ) -> None:
        """#1393: a newer promote takes over just before the block write.

        The owner check and the blocker write are one statement, so the
        old watcher cannot block the tag that the newer promote builds.
        The takeover runs in ``_list_blockers``: after any check before
        the write, and before the write.
        """
        self.assertTrue(await self._claim('1.0.0', owner='old'))
        list_blockers = project_deployments._list_blockers

        async def take_over(*args: typing.Any, **kwargs: typing.Any) -> object:
            await self.graph.execute(
                'MATCH (:Project {{id: {id}}})-[:HAS_RELEASE]->(r:Release) '
                "SET r.promote_at = '2020-01-01' RETURN r.id AS id",
                {'id': self._PROJECT},
                ['id'],
            )
            self.assertTrue(await self._claim('1.0.0', owner='new'))
            return await list_blockers(*args, **kwargs)

        old = self._job(tag='1.0.0', requested_at='old')
        with (
            _Harness('failure', patch_status=False) as harness,
            mock.patch.object(
                project_deployments, '_list_blockers', take_over
            ),
        ):
            with self.assertRaises(service.Superseded):
                await service.run_watch(self.graph, old, sleep=harness.sleep)
        self.assertEqual(0, await self._blockers())
        status = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual(('building', None), (status.status, status.error))

    async def test_a_claim_of_another_tag_does_not_supersede(self) -> None:
        """The owner is per tag: claim B does not take over A.

        A's build then fails: A blocks its release and records the
        result, and B keeps its own record.
        """
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        self.assertTrue(await self._claim('1.0.1', owner='b'))
        job_a = self._job(tag='1.0.0', requested_at='a')
        with _Harness('failure', patch_status=False) as harness:
            state = await service.run_watch(
                self.graph, job_a, sleep=harness.sleep
            )
        self.assertEqual('build_failed', state)
        harness.fail.assert_awaited_once()
        self.assertEqual('1.0.0', harness.fail.await_args.kwargs['tag'])
        self.assertEqual(1, await self._blockers('1.0.0'))
        a = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual('build_failed', a.status)
        b = await service.read_status(self.graph, self._PROJECT, '1.0.1')
        self.assertEqual('building', b.status)

    async def test_a_claim_for_another_tag_does_not_unblock_a_failed_build(
        self,
    ) -> None:
        """A claim for another tag occurs mid-watch.

        The watcher must still block its own tag when the build fails,
        and the Release of the other tag keeps its own record.
        """
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        job = self._job(tag='1.0.0', requested_at='a')
        with _Harness('in_progress', 'failure', patch_status=False) as harness:

            async def claim_other_tag(_seconds: float) -> None:
                self.assertTrue(await self._claim('1.0.1', owner='b'))

            # No Superseded: another tag does not supersede this watch.
            state = await service.run_watch(
                self.graph, job, sleep=claim_other_tag
            )
        self.assertEqual('build_failed', state)
        harness.fail.assert_awaited_once()
        self.assertEqual('1.0.0', harness.fail.await_args.kwargs['tag'])
        a = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual('build_failed', a.status)
        b = await service.read_status(self.graph, self._PROJECT, '1.0.1')
        self.assertEqual('building', b.status)

    async def test_an_ownerless_claim_for_another_tag_is_not_written(
        self,
    ) -> None:
        """A claim from before the owner field holds another tag.

        The watcher must not write over it, but still blocks its tag.
        """
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.1'}})"
            " SET r.promote_status = 'building', r.promote_at = {at}"
            ' RETURN r.id AS id',
            {'id': self._PROJECT, 'at': service.now_iso()},
            ['id'],
        )
        job = self._job(tag='1.0.0', requested_at='a')
        with _Harness('failure', patch_status=False) as harness:
            state = await service.run_watch(
                self.graph, job, sleep=harness.sleep
            )
        self.assertEqual('build_failed', state)
        self.assertEqual('1.0.0', harness.fail.await_args.kwargs['tag'])
        other = await service.read_status(self.graph, self._PROJECT, '1.0.1')
        self.assertEqual(('building', None), (other.status, other.error))

    async def test_a_watcher_with_no_release_stops(self) -> None:
        """The Release of the tag is gone: there is no claim to own.

        The watcher is superseded: it writes nothing and the queue acks.
        """
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.0'}}) "
            'DETACH DELETE r RETURN 1 AS ok',
            {'id': self._PROJECT},
            ['ok'],
        )
        job = self._job(tag='1.0.0', requested_at='a')
        with _Harness('success', patch_status=False) as harness:
            # Returns without an error, so _run_job acks the message.
            await queue._process_message(
                self.graph, {'job': job.model_dump_json()}, None
            )
        harness.complete.assert_not_awaited()
        last = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual('building', last.status)
        self.assertIsNone(last.artifact_run_id)

    async def test_a_failed_build_with_no_release_does_not_block(
        self,
    ) -> None:
        """No Release of the tag on the failure path: Superseded."""
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.0'}}) "
            'DETACH DELETE r RETURN 1 AS ok',
            {'id': self._PROJECT},
            ['ok'],
        )
        job = self._job(tag='1.0.0', requested_at='a')
        with _Harness('failure', patch_status=False) as harness:
            with self.assertRaises(service.Superseded):
                await service.run_watch(self.graph, job, sleep=harness.sleep)
        last = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual(('building', None), (last.status, last.error))

    async def test_an_ownerless_job_blocks_an_ownerless_release(
        self,
    ) -> None:
        """A job and a claim from before the owner field: it blocks."""
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.0'}})"
            " SET r.promote_status = 'building', r.promote_at = {at}"
            ' RETURN r.id AS id',
            {'id': self._PROJECT, 'at': service.now_iso()},
            ['id'],
        )
        job = self._job(tag='1.0.0')
        with _Harness('failure', patch_status=False) as harness:
            state = await service.run_watch(
                self.graph, job, sleep=harness.sleep
            )
        self.assertEqual('build_failed', state)
        harness.fail.assert_awaited_once()
        self.assertEqual('1.0.0', harness.fail.await_args.kwargs['tag'])
        self.assertEqual(1, await self._blockers('1.0.0'))
        a = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual('build_failed', a.status)

    async def _legacy_claim(self) -> None:
        """A claim from before the owner field: no owner on the Release."""
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.0'}})"
            " SET r.promote_status = 'building', r.promote_at = {at}"
            ' RETURN r.id AS id',
            {'id': self._PROJECT, 'at': service.now_iso()},
            ['id'],
        )

    async def test_a_job_with_an_owner_blocks_an_ownerless_release(
        self,
    ) -> None:
        """A job queued before the upgrade has an owner; its Release not.

        Its failed build must still block, as the status write allows.
        """
        await self._legacy_claim()
        job = self._job(tag='1.0.0', requested_at='2026-12-01T00:00:00')
        with _Harness('failure', patch_status=False) as harness:
            state = await service.run_watch(
                self.graph, job, sleep=harness.sleep
            )
        self.assertEqual('build_failed', state)
        self.assertEqual(1, await self._blockers('1.0.0'))

    async def test_an_ownerless_job_does_not_write_an_owned_release(
        self,
    ) -> None:
        """An empty owner is a check, not an unscoped write."""
        self.assertTrue(await self._claim('1.0.0', owner='new'))
        self.assertFalse(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='failed',
                tag='1.0.0',
                artifact_run_id='old-run',
                owner='',
            )
        )
        status = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual(
            ('building', None), (status.status, status.artifact_run_id)
        )

    async def _set_release_id(self, tag: str, release_id: str) -> None:
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            '-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})'
            ' SET r.id = {rid} RETURN r.id AS id',
            {'id': self._PROJECT, 'tag': tag, 'rid': release_id},
            ['id'],
        )

    async def test_an_untag_ends_the_claim_of_its_owner(self) -> None:
        """A failed dispatch takes the tag off an adopted Release.

        The claim ends in the same statement, so a retry that adopts
        the node again can claim it.
        """
        await self._set_release_id('1.0.0', 'adopted')
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        await project_deployments._untag_release_node(
            self.graph,
            project_id=self._PROJECT,
            release_id='adopted',
            owner='a',
        )
        await self.graph.execute(
            "MATCH (r:Release {{id: 'adopted'}}) SET r.tag = '1.0.0' "
            'RETURN r.id AS id',
            {},
            ['id'],
        )
        self.assertTrue(await self._claim('1.0.0', owner='b'))

    async def _add_release_of_tag(self, tag: str = '1.0.0') -> None:
        """A second Release with *tag* (adopted, or another committish)."""
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) '
            'CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: {tag}}}) '
            'RETURN p.id AS id',
            {'id': self._PROJECT, 'tag': tag},
            ['id'],
        )

    async def _release_states(self, tag: str = '1.0.0') -> list[list[str]]:
        rows = await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            '-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})'
            ' RETURN r.promote_status AS status, r.promote_owner AS owner',
            {'id': self._PROJECT, 'tag': tag},
            ['status', 'owner'],
        )
        return [
            [str(graph.parse_agtype(row[k])) for k in ('status', 'owner')]
            for row in rows
        ]

    async def test_a_second_release_of_the_tag_does_not_dispatch_twice(
        self,
    ) -> None:
        """A second Release gets the tag after the first claim.

        The claim of the tag covers every Release of it, so the second
        promote is refused while the first build runs.
        """
        self.assertTrue(await self._claim(owner='a'))
        await self._add_release_of_tag()
        self.assertFalse(await self._claim(owner='b'))
        self.assertEqual(
            [['building', 'a']],
            [s for s in await self._release_states() if s[0] != 'None'],
        )

    async def test_a_status_write_updates_every_release_of_the_tag(
        self,
    ) -> None:
        await self._add_release_of_tag()
        self.assertTrue(await self._claim(owner='a'))
        self.assertTrue(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='build_failed',
                tag='1.0.0',
                owner='a',
            )
        )
        self.assertEqual(
            [['build_failed', 'a'], ['build_failed', 'a']],
            await self._release_states(),
        )
        # Another owner on one Release of the tag: nothing is written.
        await self.graph.execute(
            'MATCH (:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(r:Release {{tag: '1.0.0'}})"
            " WITH r LIMIT 1 SET r.promote_owner = 'b' RETURN r.id AS id",
            {'id': self._PROJECT},
            ['id'],
        )
        self.assertFalse(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='success',
                tag='1.0.0',
                owner='a',
            )
        )
        self.assertEqual(
            ['build_failed', 'build_failed'],
            sorted(s for s, _owner in await self._release_states()),
        )
        # The blocker write has the same check.
        self.assertFalse(
            await project_deployments.fail_promote_build(
                self.graph,
                org_slug=self._ORG,
                project_id=self._PROJECT,
                tag='1.0.0',
                reason='build failed',
                owner='a',
            )
        )
        self.assertEqual(0, await self._blockers())

    async def test_a_watcher_result_stays_after_a_failed_enqueue(
        self,
    ) -> None:
        """The enqueue failed, but Valkey stored the job.

        The watcher wrote build_failed first.  The 'failed' write of the
        endpoint applies only while the build is still 'building'.
        """
        self.assertTrue(await self._claim(owner='a'))
        self.assertTrue(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='build_failed',
                tag='1.0.0',
                owner='a',
            )
        )
        self.assertFalse(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='failed',
                tag='1.0.0',
                owner='a',
                while_status='building',
            )
        )
        for tag in (None, '1.0.0'):
            status = await service.read_status(self.graph, self._PROJECT, tag)
            self.assertEqual('build_failed', status.status)

    async def test_a_failed_dispatch_does_not_delete_a_newer_claim(
        self,
    ) -> None:
        """A's dispatch failed and ended its claim; B then claimed.

        The cleanup of A must not delete the node that B builds.
        """
        await self._set_release_id('1.0.0', 'new-node')
        self.assertTrue(await self._claim(owner='a'))
        self.assertTrue(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='failed',
                tag='1.0.0',
                owner='a',
            )
        )
        self.assertTrue(await self._claim(owner='b'))
        await project_deployments._delete_release_node(
            self.graph,
            project_id=self._PROJECT,
            release_id='new-node',
            owner='a',
        )
        self.assertEqual([['building', 'b']], await self._release_states())
        self.assertFalse(await self._claim(owner='c'))
        # The owner can still delete its own node.
        await project_deployments._delete_release_node(
            self.graph,
            project_id=self._PROJECT,
            release_id='new-node',
            owner='b',
        )
        self.assertEqual([], await self._release_states())

    async def test_a_status_less_release_does_not_stop_a_failed_write(
        self,
    ) -> None:
        """A Release got the tag after the claim, so it has no status.

        The owner-scoped 'failed' write with while_status still applies.
        """
        self.assertTrue(await self._claim(owner='a'))
        await self._add_release_of_tag()
        self.assertTrue(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='failed',
                tag='1.0.0',
                owner='a',
                while_status='building',
            )
        )
        self.assertEqual(
            ['failed', 'failed'],
            sorted(s for s, _owner in await self._release_states()),
        )

    async def test_untag_and_adoption_clear_the_promote_owner(self) -> None:
        """A stale owner must not go with a Release into a new claim."""
        await self._set_release_id('1.0.0', 'adopted')
        self.assertTrue(await self._claim('1.0.0', owner='a'))
        await project_deployments._untag_release_node(
            self.graph,
            project_id=self._PROJECT,
            release_id='adopted',
            owner='a',
        )
        owner_status = (
            "MATCH (r:Release {{id: 'adopted'}})"
            ' RETURN r.promote_owner AS owner, r.promote_status AS status'
        )
        rows = await self.graph.execute(owner_status, {}, ['owner', 'status'])
        self.assertEqual(
            [None, None],
            [graph.parse_agtype(rows[0][k]) for k in ('owner', 'status')],
        )
        # An untagged Release that still has an owner (written before
        # this fix): adoption clears it.
        await self.graph.execute(
            "MATCH (r:Release {{id: 'adopted'}})"
            " SET r.promote_owner = 'stale', r.committish = 'abc1234'"
            ' RETURN r.id AS id',
            {},
            ['id'],
        )
        self.assertEqual(
            'adopted',
            await project_deployments._adopt_untagged_release(
                self.graph,
                project_id=self._PROJECT,
                committish='abc1234',
                tag='1.0.0',
            ),
        )
        rows = await self.graph.execute(owner_status, {}, ['owner', 'status'])
        self.assertIsNone(graph.parse_agtype(rows[0]['owner']))

    async def test_an_untag_leaves_the_claim_of_another_owner(self) -> None:
        await self._set_release_id('1.0.0', 'adopted')
        self.assertTrue(await self._claim('1.0.0', owner='b'))
        await project_deployments._untag_release_node(
            self.graph,
            project_id=self._PROJECT,
            release_id='adopted',
            owner='a',
        )
        status = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual('building', status.status)


class TagStatusTests(unittest.IsolatedAsyncioTestCase):
    """UI-6: a promote of another tag does not hide a promote's result.

    Runs against the live graph.
    """

    _PROJECT = 'test-tag-status-project'

    async def asyncSetUp(self) -> None:
        dotenv.load_dotenv()
        self.graph = graph.Graph()
        await self.graph.open()
        await self._cleanup()
        await self.graph.execute(
            'CREATE (p:Project {{id: {id}}})'
            "-[:HAS_RELEASE]->(:Release {{tag: '1.0.0'}}) "
            "CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: '1.0.1'}}) "
            'RETURN p.id AS id',
            {'id': self._PROJECT},
            ['id'],
        )

    async def asyncTearDown(self) -> None:
        await self._cleanup()
        await self.graph.close()

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) '
            'OPTIONAL MATCH (p)-[:HAS_RELEASE]->(r:Release) '
            'DETACH DELETE p, r RETURN 1 AS ok',
            {'id': self._PROJECT},
            ['ok'],
        )

    async def test_each_tag_keeps_its_own_status(self) -> None:
        # Promote 1 ends before a poll sees it; promote 2 starts after.
        await service.set_status(
            self.graph, self._PROJECT, status='success', tag='1.0.0'
        )
        await service.set_status(
            self.graph, self._PROJECT, status='building', tag='1.0.1'
        )

        first = await service.read_status(self.graph, self._PROJECT, '1.0.0')
        self.assertEqual(('success', '1.0.0'), (first.status, first.tag))
        # The project slot still shows the last promote.
        last = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual(('building', '1.0.1'), (last.status, last.tag))

    async def test_a_tag_with_no_release_still_writes_the_slot(self) -> None:
        self.assertTrue(
            await service.set_status(
                self.graph, self._PROJECT, status='building', tag='2.0.0'
            )
        )
        last = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual(('building', '2.0.0'), (last.status, last.tag))

    async def test_an_owner_needs_the_release_of_the_tag(self) -> None:
        # The owner is on the Release: with no Release, nothing is owned.
        self.assertFalse(
            await service.set_status(
                self.graph,
                self._PROJECT,
                status='building',
                tag='2.0.0',
                owner='a',
            )
        )
        last = await service.read_status(self.graph, self._PROJECT)
        self.assertEqual('idle', last.status)

    async def test_a_tag_with_no_promote_is_idle(self) -> None:
        status = await service.read_status(self.graph, self._PROJECT, '9.9.9')
        self.assertEqual('idle', status.status)
