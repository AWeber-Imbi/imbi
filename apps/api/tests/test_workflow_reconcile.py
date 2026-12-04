import unittest
from unittest import mock

from imbi.api.tickets import store as task_store
from imbi.api.workflows import sweeper


class CancelOrphanAgentTasksTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_one_failing_task_does_not_stop_the_rest(self) -> None:
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = [
            {'organization_id': 'org', 'short_id': 'T-1'},
            {'organization_id': 'org', 'short_id': 'T-2'},
        ]
        tasks = mock.AsyncMock()
        tasks.cancel_tree.side_effect = [RuntimeError('db down'), ['T-2']]
        self.assertEqual(
            await sweeper.cancel_orphan_agent_tasks(store, tasks), 1
        )
        self.assertEqual(tasks.cancel_tree.await_count, 2)
        self.assertEqual(
            tasks.cancel_tree.await_args.args[-1], task_store.STEP_ENDED
        )
        self.assertTrue(tasks.cancel_tree.await_args.kwargs['skip_reopened'])


class CancelOrphanChildRunsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_sweep_cancels_orphan_child_runs(self) -> None:
        store = mock.AsyncMock()
        store.orphan_child_runs.return_value = [{'id': 'child'}]
        store.unarchived.return_value = []
        with mock.patch.object(
            sweeper, '_try_sweep_lock', mock.AsyncMock(return_value=True)
        ):
            await sweeper.sweep_once(store)
        store.cancel.assert_awaited_once_with('child')


class RetryTaskTriggersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_sweep_calls_trigger_for_pending_tasks(self) -> None:
        """A run that the change hook failed to start is started by the
        sweep, and one failing task does not stop the rest."""
        store = mock.AsyncMock()
        store.orphan_agent_tasks.return_value = []
        store.unarchived.return_value = []
        tasks = mock.AsyncMock()
        tasks.pending_triggers.return_value = [{'id': 'a'}, {'id': 'b'}]
        trigger = mock.AsyncMock(side_effect=[RuntimeError('db down'), None])
        with mock.patch.object(
            sweeper, '_try_sweep_lock', mock.AsyncMock(return_value=True)
        ):
            await sweeper.sweep_once(store, tasks, trigger)
        tasks.pending_triggers.assert_awaited_once_with()
        self.assertEqual(
            trigger.await_args_list,
            [mock.call({'id': 'a'}, True), mock.call({'id': 'b'}, True)],
        )
