"""Swarm definitions and runs in Postgres (ADR 0029).

The ``swarms`` schema is a plain Postgres schema next to the graph,
managed like ``tickets``: the declarative ``schemata.toml`` is applied
on every start. The store lifespan also registers the change hook that
ends a project run when its ticket closes. It runs three loops:

- The sweep reconciles each run that starts project runs
  (:func:`imbi.api.swarms.service.reconcile`). It runs on one replica
  at a time.
- The purge deletes the expired and the orphaned workspace archives
  once an hour. A repeat does no harm, so it takes no lock.
- The source loop syncs the sources
  (:func:`imbi.api.swarms.sources.sync`). Each replica claims the
  sources that it syncs.
"""

import asyncio
import contextlib
import logging
import pathlib
import typing
from collections import abc

import fastapi

from imbi.api.swarms import service, sources, workspaces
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
#: Seconds after which the sweep fails a run that has no planner. A
#: start links its planner in much less time.
# ponytail: a start that is live but takes longer than this to link its
# planner gets its run failed. TicketStore.create opens its own
# transaction, so the run and its planner cannot commit together; let
# create take the connection of create_run to remove this limit.
PLANNER_LINK_SECONDS = 600.0
#: Seconds between two purges of the expired workspace archives.
PURGE_SECONDS = 3600.0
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


def _storage() -> StorageClient | None:
    from imbi.api.storage import client

    return client.get_storage()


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
    name: str,
    seconds: float,
    work: abc.Callable[[graph.Graph], abc.Awaitable[None]],
    stop: asyncio.Event,
) -> None:
    """Run ``work`` every ``seconds``."""
    while not stop.is_set():
        try:
            if (db := _graph()) is not None:
                await work(db)
        except Exception:  # noqa: BLE001 - the next pass retries
            LOGGER.warning('%s failed', name, exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds)


async def sweep(
    db: graph.Graph, store: SwarmStore, tasks: TicketStore
) -> None:
    """Reconcile each run of :meth:`SwarmStore.runs_to_reconcile`. The
    caller holds the sweep lock. First, fail each run whose start
    stopped before it linked the planner, and cancel each run of a
    cancelled initiative."""
    for failed in await store.fail_unlinked_runs(PLANNER_LINK_SECONDS):
        await service.publish(failed)
    # A cancel of an initiative can stop before it cancels its runs.
    for run in await store.runs_of_cancelled():
        await service.cancel(store, tasks, run)
    for run in await store.runs_to_reconcile():
        await service.reconcile(
            db, store, tasks, run['id'], run['organization_id']
        )


async def _sync_sources(db: graph.Graph, store: SwarmStore) -> None:
    """Sync each source with no sync attempt in the last
    :data:`SOURCE_SYNC_SECONDS`, in every organization."""
    # Imported here: they import modules that import this package.
    from imbi.api import harness
    from imbi.api.endpoints import harness as harness_endpoints
    from imbi.api.harness import marketplaces

    readers: dict[str, marketplaces.Readers | None] = {}
    # Released after the pass, so that this pass does not claim them again.
    failed: list[Row] = []
    # One claim at a time: a source that no sync started stays due.
    while (
        row := await store.claim_due_source(SOURCE_SYNC_SECONDS)
    ) is not None:
        org_id = row['organization_id']
        try:
            if org_id not in readers:
                slugs = await harness_endpoints.organization_slugs(
                    db, [org_id]
                )
                org_slug = slugs.get(org_id)
                readers[org_id] = (
                    await marketplaces.organization_readers(db, org_slug)
                    if org_slug
                    else None
                )
            if (found := readers[org_id]) is None:
                continue
            # For each source: an allowlist change reaches the next one.
            ctx = sources.Context(
                found,
                await sources.allowed_marketplaces(
                    harness.get_store(), org_id
                ),
            )
        except Exception:  # noqa: BLE001 - the next pass retries
            LOGGER.warning(
                'source %s: the sync setup failed', row['id'], exc_info=True
            )
            # No sync started: retry at the next pass, not in an hour.
            failed.append(row)
            continue
        try:
            # A "Sync now" of the source runs: do not wait for it.
            await sources.sync(store, ctx, row, row['created_by'], wait=False)
        except Exception:  # noqa: BLE001 - the next pass retries
            LOGGER.warning('source %s failed', row['id'], exc_info=True)
    for row in failed:
        await store.release_source(
            row, SOURCE_SYNC_SECONDS - SOURCE_CHECK_SECONDS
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
        # Only a close ends a project run: a comment on a closed ticket
        # must not run the close again.
        ticket_store.register_change_hook(hook, status_only=True)
        stop = asyncio.Event()

        async def reconcile(db: graph.Graph) -> None:
            async with store.sweep_lock() as locked:
                if locked:
                    await sweep(db, store, tasks)

        async def purge(_db: graph.Graph) -> None:
            if (client := _storage()) is not None:
                await workspaces.purge(store, client)

        loops = [
            asyncio.create_task(
                _every('swarms.sweep', SWEEP_SECONDS, reconcile, stop)
            ),
            asyncio.create_task(
                _every('swarms.purge', PURGE_SECONDS, purge, stop)
            ),
            asyncio.create_task(
                _every(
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
