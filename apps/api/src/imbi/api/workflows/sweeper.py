"""The archive sweep of the workflow run log (ADR 0021, Run history).

imbi-api and the engine publish run events and summary rows after the
commit, and a failed publish is only logged. This sweep is what makes
ClickHouse complete: for each run whose log is not archived, it compares
Postgres with ClickHouse and publishes again every event that ClickHouse
does not have, and the summary row when ClickHouse shows another status.

For a closed run that ClickHouse holds completely, with its terminal
summary row, the sweep deletes the run's events and step rows from
Postgres and sets ``log_archived_at``. The ``runs`` row stays. After
that, run detail reads the steps from ClickHouse.

Postgres events have no gaps, so ClickHouse is complete for a run when
it has ``last_seq`` distinct seqs, the lowest is 1, and the highest is
``last_seq``.

It runs like the agent task sweep (:mod:`imbi.api.tickets.sweeper`):
every instance runs the loop, and a Valkey lock gives each round to one
of them.

The same round cancels the agent tasks whose agent step has ended
(:func:`cancel_orphan_agent_tasks`). The engine cancels a task when
its step or its run ends, but only as best effort; this is what makes
the cancel certain. It cancels the child runs of the ``run_workflow``
steps that waited and ended the same way
(:func:`cancel_orphan_child_runs`).

It also starts again the ``ticket_state_changed`` runs of the ticket
changes that keep a ``trigger_outbox`` row (:func:`retry_task_triggers`),
and the ``ticket_commented``, ``ticket_fields_changed``, and
``ticket_labels_changed`` runs of the rows of ``comment_outbox`` and
``fields_outbox``.
The change hook starts them once, after the commit, and a failure there
is only logged. The run idempotency key makes a repeat start no second
run. It does the same for the ``deployment_recorded`` runs of the
deployments that keep a ``deployment_outbox`` row, and the
``release_recorded`` runs of the releases that keep a
``release_outbox`` row.
"""

import asyncio
import dataclasses
import datetime
import itertools
import logging
import uuid
from collections import abc

from imbi.api import initiative_facts, merge_checks, swarms, tickets
from imbi.api.swarms import service as swarm_service
from imbi.api.tickets import store as task_store
from imbi.api.workflows import deployment_trigger, release_trigger
from imbi.api.workflows import runs as run_store
from imbi.common import graph, valkey
from imbi.common.workflows import history, runtime

LOGGER = logging.getLogger(__name__)

#: How often the sweep runs.
SWEEP_INTERVAL_SECONDS = 60
_SWEEP_LOCK_KEY = 'imbi:workflows:log-sweeper'
#: Runs read per page, so memory and each ClickHouse ``IN`` list stay
#: bounded when the backlog grows.
PAGE_SIZE = 500


@dataclasses.dataclass
class SweepResult:
    """What one round did."""

    republished_events: int = 0
    republished_summaries: int = 0
    archived: int = 0


async def _try_sweep_lock() -> bool:
    """Claim this round for one instance.

    A second sweep does no harm: a republished row collapses in
    ClickHouse and an archive is idempotent. When Valkey is not
    available, every instance sweeps.
    """
    try:
        client = valkey.get_client()
        return bool(
            await client.set(
                _SWEEP_LOCK_KEY, '1', nx=True, ex=SWEEP_INTERVAL_SECONDS
            )
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('workflow run sweep lock acquire failed', exc_info=True)
        return True


async def _sweep_run(
    store: run_store.RunStore,
    run: history.Row,
    events: dict[str, tuple[int, int, int]],
    summaries: dict[str, str],
    result: SweepResult,
) -> None:
    run_id = str(run['id'])
    last_seq = run['last_seq']
    complete = True
    if last_seq and events.get(run_id) != (last_seq, 1, last_seq):
        complete = False
        stored = await history.stored_seqs(run)
        missing = [seq for seq in range(1, last_seq + 1) if seq not in stored]
        rows = await store.events_with_seqs(run['id'], missing)
        await history.publish(run, rows, summary=False)
        result.republished_events += len(rows)
    if summaries.get(run_id) != run['status']:
        complete = False
        await history.publish(run, [], summary=True)
        result.republished_summaries += 1
    # A failed run in its hold is not archived: skip the UPDATE that
    # would not match. ``archive`` still checks it.
    held = run['status'] == 'failed' and (
        run['closed_at']
        > datetime.datetime.now(datetime.UTC) - run_store.FAILED_RUN_HOLD
    )
    if (
        complete
        and not held
        and run['status'] in runtime.CLOSED
        and await store.archive(run['id'], last_seq)
    ):
        result.archived += 1


async def _sweep_batch(
    store: run_store.RunStore,
    organization_id: str,
    batch: list[history.Row],
    result: SweepResult,
) -> None:
    """Sweep the runs of one organization in one page.

    A ClickHouse failure skips this batch only, so the other
    organizations are still swept.
    """
    ids = [str(run['id']) for run in batch]
    try:
        events = await history.event_counts(organization_id, ids)
        summaries = await history.summaries(organization_id, ids)
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Workflow run sweep failed for organization %s',
            organization_id,
            exc_info=True,
        )
        return
    for run in batch:
        try:
            await _sweep_run(store, run, events, summaries, result)
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Workflow run sweep failed for run %s',
                run['id'],
                exc_info=True,
            )


async def cancel_orphan_agent_tasks(
    store: run_store.RunStore, tasks: tickets.TicketStore
) -> int:
    """Cancel the open tasks of agent steps that ended, and their open
    descendants, as the cancel of the engine does. A descendant that a
    person reopened, and its subtree, is left alone: it is not the
    step's work. Return how many tickets got the cancel.

    See :meth:`run_store.RunStore.orphan_agent_tasks` and
    :meth:`tickets.TicketStore.cancel_tree`.
    """
    actor = tickets.Actor('system', 'imbi-workflows-reconciler', 'api')
    cancelled = 0
    for task in await store.orphan_agent_tasks():
        try:
            cancelled += len(
                await tasks.cancel_tree(
                    task, actor, task_store.STEP_ENDED, skip_reopened=True
                )
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Failed to cancel agent task %s of an ended step',
                task['short_id'],
                exc_info=True,
            )
    if cancelled:
        LOGGER.info('Cancelled %d agent tasks of ended steps', cancelled)
    return cancelled


async def cancel_orphan_child_runs(store: run_store.RunStore) -> int:
    """Cancel the open child runs of waiting ``run_workflow`` steps that
    ended. Return how many.

    See :meth:`run_store.RunStore.orphan_child_runs`. A child run that
    closed since the query is not an error.
    """
    cancelled = 0
    for run in await store.orphan_child_runs():
        try:
            cancelled += await store.cancel(run['id'])
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Failed to cancel child run %s of an ended step',
                run['id'],
                exc_info=True,
            )
    if cancelled:
        LOGGER.info('Cancelled %d child runs of ended steps', cancelled)
    return cancelled


async def cancel_orphan_swarm_runs(
    store: run_store.RunStore,
    swarm_store: swarms.SwarmStore,
    tasks: tickets.TicketStore,
) -> int:
    """Cancel the open swarm runs of ``run_swarm`` steps that ended,
    when the cancel of the engine was lost. Return how many.

    See :meth:`run_store.RunStore.orphan_swarm_runs`.
    """
    cancelled = 0
    for run in await store.orphan_swarm_runs():
        try:
            if await swarm_service.cancel(swarm_store, tasks, run):
                cancelled += 1
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Failed to cancel swarm run %s of an ended step',
                run['id'],
                exc_info=True,
            )
    if cancelled:
        LOGGER.info('Cancelled %d swarm runs of ended steps', cancelled)
    return cancelled


async def retry_task_triggers(
    tasks: tickets.TicketStore, trigger: task_store.ChangeHook
) -> None:
    """Call ``trigger`` again for each ticket with a ``trigger_outbox``,
    ``comment_outbox``, or ``fields_outbox`` row."""
    for task in await tasks.pending_triggers():
        try:
            await trigger(task, True)
        except Exception:  # noqa: BLE001 -- the next round tries again
            LOGGER.warning(
                'ticket_state_changed retry failed for ticket %s',
                task['id'],
                exc_info=True,
            )


async def _retry_outboxes(
    deployments: deployment_trigger.DeploymentTrigger | None,
    releases: release_trigger.ReleaseTrigger | None,
) -> None:
    """Start the missed runs of finished deployments and of releases of
    releasable projects."""
    if deployments is not None:
        try:
            await deployments.start()
        except Exception:  # the next round tries again
            LOGGER.exception('deployment_recorded retry failed')
    if releases is not None:
        try:
            await releases.start()
        except Exception:  # the next round tries again
            LOGGER.exception('release_recorded retry failed')


async def sweep_once(
    store: run_store.RunStore,
    tasks: tickets.TicketStore | None = None,
    trigger: task_store.ChangeHook | None = None,
    deployments: deployment_trigger.DeploymentTrigger | None = None,
    swarm_store: swarms.SwarmStore | None = None,
    releases: release_trigger.ReleaseTrigger | None = None,
    db: abc.Callable[[], graph.Graph | None] | None = None,
) -> SweepResult:
    """Republish what ClickHouse does not have and archive complete runs.

    Cancel the child runs of waiting ``run_workflow`` steps that ended.
    With ``tasks``, also cancel the tasks of agent steps that ended, fail
    the pending checks that got no result in time, and
    with ``trigger`` too, start the missed runs of ticket changes. With
    ``deployments``, start the missed runs of finished deployments, and
    with ``releases``, those of releases of releasable projects.
    With ``tasks`` and ``swarm_store``, cancel the swarm runs of
    ``run_swarm`` steps that ended. With ``tasks`` and ``db``, move the
    tickets of initiatives by their facts (:mod:`imbi.api.
    initiative_facts`), apply the proposals of the PM agent whose apply
    stopped (:func:`imbi.api.pm_proposals.retry`), and send the checks of
    the gates before a merge (:mod:`imbi.api.merge_checks`).
    """
    result = SweepResult()
    if not await _try_sweep_lock():
        return result
    try:
        await cancel_orphan_child_runs(store)
    except Exception:  # noqa: BLE001 -- the next round tries again
        LOGGER.warning('Child run reconcile failed', exc_info=True)
    if tasks is not None:
        try:
            await cancel_orphan_agent_tasks(store, tasks)
        except Exception:  # noqa: BLE001 -- the next round tries again
            LOGGER.warning('Agent task reconcile failed', exc_info=True)
        if swarm_store is not None:
            try:
                await cancel_orphan_swarm_runs(store, swarm_store, tasks)
            except Exception:  # noqa: BLE001 -- the next round tries again
                LOGGER.warning('Swarm run reconcile failed', exc_info=True)
        if trigger is not None:
            try:
                await retry_task_triggers(tasks, trigger)
            except Exception:  # noqa: BLE001 -- the next round tries again
                LOGGER.warning(
                    'ticket_state_changed retry failed', exc_info=True
                )
        # Before the facts, so that a promotion sees the checks that ended.
        try:
            await tasks.expire_checks()
        except Exception:  # noqa: BLE001 -- the next round tries again
            LOGGER.warning('Check expiry failed', exc_info=True)
        if db is not None and (found := db()) is not None:
            await _initiatives(found, tasks)
    await _retry_outboxes(deployments, releases)
    after: tuple[str, uuid.UUID] | None = None
    while page := await store.unarchived(after, PAGE_SIZE):
        after = (page[-1]['organization_id'], page[-1]['id'])
        for organization_id, group in itertools.groupby(
            page, key=lambda run: run['organization_id']
        ):
            await _sweep_batch(store, organization_id, list(group), result)
    # Last: it waits for GitHub, and the work above must not wait for it.
    if tasks is not None and db is not None and (found := db()) is not None:
        await _merge_checks(found, tasks)
    if result != SweepResult():
        LOGGER.info('Workflow run sweep: %s', result)
    return result


async def _initiatives(db: graph.Graph, tasks: tickets.TicketStore) -> None:
    """Move the tickets of initiatives by their facts, and apply the
    proposals of the PM agent whose apply stopped."""
    # Imported here: it imports the endpoints, which import this package.
    from imbi.api import pm_proposals

    try:
        await initiative_facts.reconcile(db, tasks)
    except Exception:  # noqa: BLE001 -- the next round tries again
        LOGGER.warning('Initiative facts failed', exc_info=True)
    try:
        await pm_proposals.retry(db, tasks)
    except Exception:  # noqa: BLE001 -- the next round tries again
        LOGGER.warning('PM proposal retry failed', exc_info=True)


async def _merge_checks(db: graph.Graph, tasks: tickets.TicketStore) -> None:
    try:
        await merge_checks.reconcile(db, tasks)
    except Exception:  # noqa: BLE001 -- the next round tries again
        LOGGER.warning('Merge checks failed', exc_info=True)


async def run_sweeper(
    store: run_store.RunStore,
    tasks: tickets.TicketStore,
    trigger: task_store.ChangeHook,
    *,
    stop: asyncio.Event,
    deployments: deployment_trigger.DeploymentTrigger | None = None,
    swarm_store: swarms.SwarmStore | None = None,
    releases: release_trigger.ReleaseTrigger | None = None,
    db: abc.Callable[[], graph.Graph | None] | None = None,
) -> None:
    """Sweep every :data:`SWEEP_INTERVAL_SECONDS` until ``stop`` is set.

    The loop waits before its first sweep, so a ClickHouse outage is
    not in the startup path.
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=SWEEP_INTERVAL_SECONDS)
        except TimeoutError:
            pass
        else:
            return
        try:
            await sweep_once(
                store, tasks, trigger, deployments, swarm_store, releases, db
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning('Workflow run sweep failed', exc_info=True)
