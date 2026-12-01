"""Swarm definitions and runs in Postgres (ADR 0029).

The ``swarms`` schema is a plain Postgres schema next to the graph,
managed like ``tickets``: the declarative ``schemata.toml`` is applied
on every start. The store lifespan also registers the change hook that
ends a project run when its ticket closes, and runs the sweep that
reconciles each run that starts project runs
(:func:`imbi.api.swarms.service.reconcile`) and the loop that syncs the
sources (:func:`imbi.api.swarms.sources.sync`), each on one replica at a
time.
"""

import asyncio
import contextlib
import logging
import pathlib
import typing
from collections import abc

import fastapi

from imbi.api.swarms import service, sources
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

LOGGER = logging.getLogger(__name__)

SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'

#: Seconds between two sweeps of the open runs.
SWEEP_SECONDS = 30.0
#: Seconds between two checks for sources to sync, and between two
#: syncs of one source (ADR 0029, Sources).
# ponytail: one loop of imbi-api syncs the sources of every org; move to
# a scheduler system task per org when the scheduler store has the org
# scope (audit item 12).
SOURCE_CHECK_SECONDS = 300.0
SOURCE_SYNC_SECONDS = 3600.0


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


async def _every(
    store: SwarmStore,
    key: str,
    seconds: float,
    work: abc.Callable[[graph.Graph], abc.Awaitable[None]],
    stop: asyncio.Event,
) -> None:
    """Run ``work`` every ``seconds``, on one replica at a time."""
    while not stop.is_set():
        try:
            async with store.sweep_lock(key) as locked:
                if locked and (db := _graph()) is not None:
                    await work(db)
        except Exception:  # noqa: BLE001 - the next pass retries
            LOGGER.warning('%s failed', key, exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds)


async def _sync_sources(db: graph.Graph, store: SwarmStore) -> None:
    """Sync each source with no sync attempt in the last
    :data:`SOURCE_SYNC_SECONDS`, in every organization."""
    # Imported here: they import modules that import this package.
    from imbi.api import harness
    from imbi.api.endpoints import harness as harness_endpoints

    due = await store.due_sources(SOURCE_SYNC_SECONDS)
    slugs = await harness_endpoints.organization_slugs(
        db, sorted({row['organization_id'] for row in due})
    )
    for row in due:
        if org_slug := slugs.get(row['organization_id']):
            await sources.sync(
                db,
                store,
                harness.get_store(),
                org_slug,
                row,
                row['created_by'],
            )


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

        async def reconcile(db: graph.Graph) -> None:
            for run in await store.dispatching_runs():
                await service.reconcile(
                    db, store, tasks, run['id'], run['organization_id']
                )

        loops = [
            asyncio.create_task(
                _every(store, 'swarms.sweep', SWEEP_SECONDS, reconcile, stop)
            ),
            asyncio.create_task(
                _every(
                    store,
                    'swarms.sources',
                    SOURCE_CHECK_SECONDS,
                    lambda db: _sync_sources(db, store),
                    stop,
                )
            ),
        ]
        try:
            yield store
        finally:
            ticket_store.unregister_change_hook(hook)
            stop.set()
            for loop in loops:
                loop.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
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
