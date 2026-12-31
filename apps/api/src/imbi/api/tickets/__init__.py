"""Ticket state in Postgres (ADR 0020, ADR 0028).

The ``tickets`` schema holds ticket state. It is a plain Postgres
schema next to the graph, managed like the scheduler store: the
declarative ``schemata.toml`` is applied on every start.

The store lifespan also runs the archive sweep
(:mod:`imbi.api.tickets.sweeper`) and the handoff delivery
(:mod:`imbi.api.tickets.handoffs`), because both need the store's
connection pool.
"""

import asyncio
import contextlib
import pathlib
import typing
from collections import abc

import fastapi

from imbi.api.tickets import handoffs, log, sweeper
from imbi.api.tickets.store import (
    IMBI,
    MAX_MOVED,
    REQUEST_ANSWER,
    SCHEMA,
    Actor,
    CancelPending,
    CancelReason,
    ChainNotRunning,
    ChainPinned,
    ConcurrencyLimit,
    DigestMismatch,
    EventIdConflict,
    FollowsParent,
    GateCycle,
    HandOff,
    InitiativeClosed,
    InitiativeNotFound,
    Link,
    LinkKind,
    NewEvent,
    NewRequest,
    NewTask,
    NotAnswerer,
    NotApprover,
    OtherInitiative,
    Outcome,
    ParentCycle,
    ParentNotFound,
    PlacedByPerson,
    Pool,
    ReopenRefused,
    RequestKeyConflict,
    RequestNotFound,
    RequestNotOpen,
    Resolution,
    ResolutionInvalid,
    RolesChanged,
    SelfDependency,
    SessionClosed,
    SessionNotFound,
    SessionOpen,
    SlackChannelNotConnected,
    SlackChannelSet,
    StageChanged,
    TaskArchived,
    TaskChanged,
    TaskClaimed,
    TaskClosed,
    TaskNotFound,
    TaskOpen,
    TicketHeld,
    TicketStarted,
    TicketStore,
    TooManyTickets,
    TransitionInvalid,
    Usage,
    WrongAssigneeKind,
    effective_roles,
    follows_process,
    in_process,
    register_agent_resolver,
    register_commit_reader,
    register_owner_resolver,
    url_key,
)
from imbi.common import lifespan, relational

SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'

#: The advisory lock of the initializer. It keeps the key of the
#: ``agent_runtime`` schema, so that a pod of the previous release and
#: this one never initialize at the same time (ADR 0028).
LOCK_KEY = 'imbi.api.initialize.agent_runtime'


async def initialize() -> None:
    """Create the ``tickets`` schema, tables, and indexes, and move the
    ``agent_runtime`` tables of an earlier install there."""
    await relational.initialize(
        SCHEMA, relational.load_schemata(SCHEMATA_PATH), LOCK_KEY
    )
    await relational.initialize_deleted_organizations()


def create_pool() -> Pool:
    """Return an unopened connection pool for the task store."""
    return relational.create_pool()


_pool: Pool | None = None


def pool() -> Pool:
    """Return the pool that :func:`store_lifespan` opened.

    The secret broker, harness, workflow, and model call stores use
    this one pool. A pool for each store took more connections than
    Postgres permits when imbi-api has two replicas. The swarm store
    keeps its own pool: its sweep holds a connection while it takes
    more, and must not wait on the other stores. Register
    :func:`store_lifespan` before a hook that calls this; it closes the
    pool after those hooks exit.

    Raises:
        RuntimeError: :func:`store_lifespan` has not opened the pool.

    """
    if _pool is None:
        raise RuntimeError('store_lifespan has not opened the pool')
    return _pool


@contextlib.asynccontextmanager
async def store_lifespan() -> abc.AsyncGenerator[TicketStore]:
    """Initialize the schema, hold the task store open, and sweep."""
    global _pool
    await initialize()
    candidate = create_pool()
    try:
        await candidate.open()
        _pool = candidate
        store = TicketStore(candidate)
        await store.move_legacy_projects()
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(sweeper.run_sweeper(store, stop=stop)),
            asyncio.create_task(handoffs.run(store, stop=stop)),
        ]
        try:
            yield store
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    finally:
        _pool = None
        await candidate.close()


async def _inject_store(
    context: lifespan.InjectLifespan,
) -> abc.AsyncIterator[TicketStore]:
    yield context.get_state(store_lifespan)


Store = typing.Annotated[TicketStore, fastapi.Depends(_inject_store)]

__all__ = [
    'IMBI',
    'MAX_MOVED',
    'REQUEST_ANSWER',
    'SCHEMA',
    'Actor',
    'CancelPending',
    'CancelReason',
    'ChainNotRunning',
    'ChainPinned',
    'ConcurrencyLimit',
    'DigestMismatch',
    'EventIdConflict',
    'FollowsParent',
    'GateCycle',
    'HandOff',
    'InitiativeClosed',
    'InitiativeNotFound',
    'Link',
    'LinkKind',
    'NewEvent',
    'NewRequest',
    'NewTask',
    'NotAnswerer',
    'NotApprover',
    'OtherInitiative',
    'Outcome',
    'ParentCycle',
    'ParentNotFound',
    'PlacedByPerson',
    'Pool',
    'ReopenRefused',
    'RequestKeyConflict',
    'RequestNotFound',
    'RequestNotOpen',
    'Resolution',
    'ResolutionInvalid',
    'RolesChanged',
    'SelfDependency',
    'SessionClosed',
    'SessionNotFound',
    'SessionOpen',
    'SlackChannelNotConnected',
    'SlackChannelSet',
    'StageChanged',
    'Store',
    'TaskArchived',
    'TaskChanged',
    'TaskClaimed',
    'TaskClosed',
    'TaskNotFound',
    'TaskOpen',
    'TicketHeld',
    'TicketStarted',
    'TicketStore',
    'TooManyTickets',
    'TransitionInvalid',
    'Usage',
    'WrongAssigneeKind',
    'create_pool',
    'effective_roles',
    'follows_process',
    'handoffs',
    'in_process',
    'initialize',
    'log',
    'pool',
    'register_agent_resolver',
    'register_commit_reader',
    'register_owner_resolver',
    'store_lifespan',
    'sweeper',
    'url_key',
]
