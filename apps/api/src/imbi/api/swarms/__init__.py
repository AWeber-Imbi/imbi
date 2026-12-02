"""Swarm definitions and runs in Postgres (ADR 0029).

The ``swarms`` schema is a plain Postgres schema next to the graph,
managed like ``tickets``: the declarative ``schemata.toml`` is applied
on every start. The store lifespan also registers the change hook that
ends a project run when its ticket closes, and runs the sweep that
reconciles each run that starts project runs
(:func:`imbi.api.swarms.service.reconcile`) and deletes the expired
workspace archives, on one replica at a time.
"""

import asyncio
import contextlib
import logging
import pathlib
import time
import typing
from collections import abc

import fastapi

from imbi.api.swarms import service, workspaces
from imbi.api.swarms.store import (
    SCHEMA,
    Fields,
    Row,
    Selection,
    SwarmStore,
    Version,
)
from imbi.api.tickets import TicketStore, create_pool
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, lifespan, relational

if typing.TYPE_CHECKING:
    from imbi.api.storage import StorageClient

LOGGER = logging.getLogger(__name__)

SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'

#: Seconds between two sweeps of the open runs.
SWEEP_SECONDS = 30.0
#: Seconds between two purges of the expired workspace archives.
PURGE_SECONDS = 3600.0


async def initialize() -> None:
    """Create the ``swarms`` schema."""
    await relational.initialize(
        SCHEMA,
        relational.load_schemata(SCHEMATA_PATH),
        f'imbi.api.initialize.{SCHEMA}',
    )
    await relational.initialize_deleted_organizations()


def _graph() -> graph.Graph | None:
    # Imported here: imbi.api.lifespans imports this package.
    from imbi.api import lifespans

    return lifespans.get_graph()


def _storage() -> StorageClient | None:
    from imbi.api import lifespans

    return lifespans.get_storage()


class _Hook:
    """End the project run of a ticket that closed."""

    def __init__(self, store: SwarmStore, tasks: TicketStore) -> None:
        self._store, self._tasks = store, tasks

    async def __call__(self, ticket: Row, _outbox: bool) -> None:
        db = _graph()
        if (
            db is None
            or ticket['origin_kind'] != ticket_store.SWARM_RUN_ORIGIN
            or ticket['status'] != 'closed'
        ):
            return
        await service.ticket_closed(db, self._store, self._tasks, ticket)


async def _sweep(
    store: SwarmStore, tasks: TicketStore, stop: asyncio.Event
) -> None:
    purged = -PURGE_SECONDS
    while not stop.is_set():
        try:
            async with store.sweep_lock() as locked:
                if locked and (db := _graph()) is not None:
                    for run in await store.dispatching_runs():
                        await service.reconcile(
                            db, store, tasks, run['id'], run['organization_id']
                        )
                    now = time.monotonic()
                    client = _storage()
                    if client and now - purged >= PURGE_SECONDS:
                        purged = now
                        await workspaces.purge(store, client)
        except Exception:  # noqa: BLE001 - the next sweep retries
            LOGGER.warning('Swarm sweep failed', exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), SWEEP_SECONDS)


@contextlib.asynccontextmanager
async def store_lifespan() -> abc.AsyncGenerator[SwarmStore]:
    """Initialize the schema, hold the store open, and sweep."""
    await initialize()
    pool = create_pool()
    try:
        await pool.open()
        store = SwarmStore(pool)
        tasks = TicketStore(pool)
        hook = _Hook(store, tasks)
        ticket_store.register_change_hook(hook)
        stop = asyncio.Event()
        sweep = asyncio.create_task(_sweep(store, tasks, stop))
        try:
            yield store
        finally:
            ticket_store.unregister_change_hook(hook)
            stop.set()
            sweep.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep
    finally:
        await pool.close()


async def _inject_store(
    context: lifespan.InjectLifespan,
) -> abc.AsyncIterator[SwarmStore]:
    yield context.get_state(store_lifespan)


Store = typing.Annotated[SwarmStore, fastapi.Depends(_inject_store)]

__all__ = [
    'Fields',
    'Row',
    'Selection',
    'Store',
    'SwarmStore',
    'Version',
    'initialize',
    'store_lifespan',
]
