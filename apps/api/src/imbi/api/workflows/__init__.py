"""Workflow definitions and runs in Postgres (ADR 0021).

The ``workflows`` schema holds definitions and the ``workflow_runtime``
schema holds runs. They are plain Postgres schemas next to the graph,
managed like ``tickets``: the declarative schemata are applied on
every start. imbi-api owns both; imbi-workflows executes the runs.

The store lifespan also runs the archive sweep of the run log and the
reconcile of agent step tasks and the retry of missed
ticket-started (``ticket_state_changed``, ``ticket_commented``,
``ticket_fields_changed``, ``ticket_labels_changed``),
``deployment_recorded``, and
``release_recorded`` runs (:mod:`imbi.api.workflows.sweeper`), because
they need the pool.
"""

import asyncio
import contextlib
import pathlib
import typing
from collections import abc

import fastapi

from imbi.api.swarms import SwarmStore
from imbi.api.tickets import TicketStore, create_pool
from imbi.api.tickets import pool as shared_pool
from imbi.api.tickets import store as task_store
from imbi.api.workflows import (
    deployment_trigger,
    plugin_calls,
    release_trigger,
    runs,
    sweeper,
    ticket_trigger,
)
from imbi.api.workflows.runs import NewRun, NotActive, RunStore
from imbi.api.workflows.store import (
    SCHEMA,
    Definition,
    Pool,
    Row,
    Trigger,
    WorkflowStore,
    agent_ids,
)
from imbi.common import deployments, graph, lifespan, pauses, relational
from imbi.common.workflows import runtime

SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'
RUNTIME_SCHEMATA_PATH = pathlib.Path(__file__).parent / 'runtime_schemata.toml'

_runs: RunStore | None = None
_plugin_calls: plugin_calls.PluginCallStore | None = None


async def initialize() -> None:
    """Create the ``workflows`` and ``workflow_runtime`` schemas."""
    for schema, path in (
        (SCHEMA, SCHEMATA_PATH),
        (runtime.SCHEMA, RUNTIME_SCHEMATA_PATH),
    ):
        await relational.initialize(
            schema,
            relational.load_schemata(path),
            f'imbi.api.initialize.{schema}',
        )
    await relational.initialize_deleted_organizations()
    # imbi-workflows reads the pause in its claim query.
    await pauses.initialize()


def _graph() -> graph.Graph | None:
    # Imported here: imbi.api.lifespans imports this package.
    from imbi.api import lifespans

    return lifespans.get_graph()


@contextlib.asynccontextmanager
async def store_lifespan() -> abc.AsyncGenerator[WorkflowStore]:
    """Initialize the schemas, hold the workflow stores open, and sweep."""
    global _runs, _plugin_calls
    await initialize()
    pool = shared_pool()
    try:
        _runs = RunStore(pool)
        _plugin_calls = plugin_calls.PluginCallStore(pool)
        definitions = WorkflowStore(pool)
        tasks = TicketStore(pool)
        trigger = ticket_trigger.TaskTrigger(definitions, _runs, tasks, _graph)
        task_store.register_change_hook(trigger)
        task_store.register_outbox_filter(ticket_trigger.has_bindings)
        task_store.register_comment_filter(ticket_trigger.has_comment_bindings)
        task_store.register_fields_filter(ticket_trigger.has_fields_bindings)
        task_store.register_labels_filter(ticket_trigger.has_labels_bindings)
        announcer = deployment_trigger.DeploymentTrigger(
            definitions,
            _runs,
            deployment_trigger.Outbox(pool),
            deployment_trigger.Facts(pool, _graph).payload,
        )
        deployments.register_announcer(announcer)
        releases = release_trigger.ReleaseTrigger(
            definitions,
            _runs,
            release_trigger.Outbox(pool),
            release_trigger.Facts(pool).payload,
        )
        release_trigger.register(releases)
        stop = asyncio.Event()
        sweep = asyncio.create_task(
            sweeper.run_sweeper(
                _runs,
                tasks,
                trigger,
                stop=stop,
                deployments=announcer,
                releases=releases,
                swarm_store=SwarmStore(pool),
                db=_graph,
            )
        )
        try:
            yield definitions
        finally:
            task_store.unregister_change_hook(trigger)
            task_store.register_outbox_filter(None)
            task_store.register_comment_filter(None)
            task_store.register_fields_filter(None)
            task_store.register_labels_filter(None)
            deployments.register_announcer(None)
            release_trigger.register(None)
            stop.set()
            sweep.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep
    finally:
        _runs = None
        _plugin_calls = None


def run_store() -> RunStore:
    """Return the run store that :func:`store_lifespan` opened.

    A function, not lifespan state, so the deploy endpoint reaches it
    only when a caller sends an idempotency key.
    """
    if _runs is None:
        raise RuntimeError('store_lifespan has not opened the run store')
    return _runs


def plugin_call_store() -> plugin_calls.PluginCallStore:
    """Return the plugin step call store that :func:`store_lifespan`
    opened (ADR 0032)."""
    if _plugin_calls is None:
        raise RuntimeError('store_lifespan has not opened the call store')
    return _plugin_calls


async def _inject_store(
    context: lifespan.InjectLifespan,
) -> abc.AsyncIterator[WorkflowStore]:
    yield context.get_state(store_lifespan)


Store = typing.Annotated[WorkflowStore, fastapi.Depends(_inject_store)]
Runs = typing.Annotated[RunStore, fastapi.Depends(run_store)]
PluginCalls = typing.Annotated[
    plugin_calls.PluginCallStore, fastapi.Depends(plugin_call_store)
]

__all__ = [
    'SCHEMA',
    'Definition',
    'NewRun',
    'NotActive',
    'PluginCalls',
    'Pool',
    'Row',
    'RunStore',
    'Runs',
    'Store',
    'Trigger',
    'WorkflowStore',
    'agent_ids',
    'create_pool',
    'initialize',
    'plugin_call_store',
    'plugin_calls',
    'run_store',
    'runs',
    'store_lifespan',
    'sweeper',
]
